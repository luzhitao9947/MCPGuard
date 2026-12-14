#define _POSIX_C_SOURCE 200809L
#include "fault.h"
#include "route_config.h"

#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#define MAX_RULES 32
#define CONFIG_MAX (32U * 1024U)

struct fault_rule {
    char id[49];
    char tool[MCP_NAME_MAX + 1];
    json_object *request_id;
    char contains[129];
    enum fault_direction direction;
    struct fault_effect effect;
    struct fault_workflow required_workflow;
    uint64_t sequence;
    uint64_t start;
    uint64_t end;
    uint64_t limit;
    uint64_t hits;
    uint64_t chance;
};

struct faults {
    struct fault_rule rules[MAX_RULES];
    size_t count;
    unsigned references;
    uint64_t seed;
    uint64_t started;
    uint64_t sequence;
};

static uint64_t milliseconds(void)
{
    struct timespec now = {0};
    clock_gettime(CLOCK_MONOTONIC, &now);
    return (uint64_t)now.tv_sec * 1000 + (uint64_t)now.tv_nsec / 1000000;
}

static bool setting(json_object *obj, const char *name, uint64_t fallback, uint64_t max, uint64_t *out)
{
    json_object *field = NULL;
    *out = fallback;
    if (!json_object_object_get_ex(obj, name, &field)) {
        return true;
    }
    if (!json_object_is_type(field, json_type_int) || json_object_get_int64(field) < 0 ||
        json_object_get_uint64(field) > max) {
        return false;
    }
    *out = json_object_get_uint64(field);
    return true;
}

static bool action_parse(const char *name, enum fault_action *action)
{
    static const char *const names[] = {
        "delay", "timeout", "http", "rpc", "sse_cut", "bad_json",
        "mutate", "tool_error", "drop", "sse_duplicate", "sse_reorder"
    };
    for (size_t i = 0; name && i < sizeof(names) / sizeof(names[0]); i++) {
        if (!strcmp(names[i], name)) {
            *action = (enum fault_action)i;
            return true;
        }
    }
    return false;
}

static bool read_workflow(struct fault_workflow *workflow, json_object *identity);

static bool parse_rule(struct fault_rule *rule, json_object *value, const struct route_config *routing)
{
    const char *id = mcp_string(value, "id", 48);
    const char *direction = mcp_string(value, "direction", 16);
    const char *point = mcp_string(value, "injectionPoint", 24);
    const char *selection = mcp_string(value, "selectionKey", 16);
    const char *action = mcp_string(value, "action", 16);
    const char *tool = mcp_string(value, "tool", MCP_NAME_MAX);
    const char *source = mcp_string(value, "upstream", 16);
    const char *contains = mcp_string(value, "contains", 128);
    json_object *field = NULL;
    uint64_t parameter = 0;
    if (!id || !*id || strspn(id, "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-") != strlen(id) ||
        (json_object_object_get_ex(value, "injectionPoint", &field) && !point) ||
        (json_object_object_get_ex(value, "selectionKey", &field) && (!selection || strcmp(selection, "workflow"))) ||
        !direction || !action_parse(action, &rule->effect.action) ||
        (json_object_object_get_ex(value, "tool", &field) && !tool) ||
        (json_object_object_get_ex(value, "upstream", &field) && !source) ||
        (json_object_object_get_ex(value, "contains", &field) && (!contains || !*contains)) ||
        !setting(value, "sequence", 0, INT64_MAX, &rule->sequence) ||
        !setting(value, "startMs", 0, INT64_MAX, &rule->start) ||
        !setting(value, "endMs", INT64_MAX, INT64_MAX, &rule->end) || rule->start > rule->end ||
        !setting(value, "limit", UINT64_MAX, INT64_MAX, &rule->limit) ||
        !setting(value, "probabilityBps", 10000, 10000, &rule->chance) ||
        !setting(value, "value", 0, 5000, &parameter)) {
        return false;
    }
    if (!strcmp(direction, "request")) {
        rule->direction = FAULT_REQUEST;
    } else if (!strcmp(direction, "response")) {
        rule->direction = FAULT_RESPONSE;
    } else if (!strcmp(direction, "event")) {
        rule->direction = FAULT_EVENT;
    } else {
        return false;
    }
    rule->effect.direction = rule->direction;
    rule->effect.workflow_key = selection != NULL;
    if (json_object_object_get_ex(value, "workflowMatch", &field) &&
        (!rule->effect.workflow_key || json_object_object_length(field) != FAULT_WORKFLOW_FIELDS ||
         !read_workflow(&rule->required_workflow, field))) {
        return false;
    }
    if (point) {
        if (rule->direction != FAULT_REQUEST || rule->effect.action != FAULT_HTTP) {
            return false;
        }
        if (!strcmp(point, "pre_request")) {
            rule->effect.point = FAULT_PRE_REQUEST;
        } else if (!strcmp(point, "upstream_connect")) {
            rule->effect.point = FAULT_UPSTREAM_CONNECT;
        } else if (!strcmp(point, "response_headers")) {
            rule->effect.point = FAULT_RESPONSE_HEADERS;
        } else {
            return false;
        }
    } else if (rule->direction == FAULT_EVENT) {
        rule->effect.point = FAULT_RESPONSE_EVENT;
    } else if (rule->effect.action == FAULT_BAD_JSON) {
        rule->effect.point = FAULT_WIRE_OUTPUT;
    }
    bool event_action = rule->effect.action == FAULT_CUT || rule->effect.action == FAULT_DUPLICATE ||
                        rule->effect.action == FAULT_REORDER;
    if ((rule->direction == FAULT_EVENT) != event_action ||
        ((rule->effect.action == FAULT_DELAY || rule->effect.action == FAULT_TIMEOUT) && !parameter) ||
        (rule->effect.action == FAULT_HTTP && parameter != 500 && parameter != 502 && parameter != 503)) {
        return false;
    }
    if (routing) {
        static const char *const keys[] = {"id", "direction", "action", "tool", "contains", "sequence",
            "startMs", "endMs", "limit", "probabilityBps", "value", "requestId", "injectionPoint", "selectionKey", "workflowMatch"};
        json_object_object_foreach(value, key, supplied) {
            (void)supplied;
            size_t index = 0;
            while (index < sizeof(keys) / sizeof(keys[0]) && strcmp(key, keys[index])) {
                index++;
            }
            if (index == sizeof(keys) / sizeof(keys[0])) {
                return false;
            }
        }
        if (source || (tool && !route_config_known_tool(routing, tool))) {
            return false;
        }
        if (tool) {
            memcpy(rule->tool, tool, strlen(tool) + 1);
        }
    } else if (tool || source) {
        const char *public_name = tool ? tool : (!strcmp(source, "documents") ? "documents__search" :
                                                 !strcmp(source, "operations") ? "operations__add" : "");
        if (!strcmp(public_name, "documents__search") && (!source || !strcmp(source, "documents"))) {
            memcpy(rule->tool, "documents__search", sizeof("documents__search"));
        } else if (!strcmp(public_name, "operations__add") && (!source || !strcmp(source, "operations"))) {
            memcpy(rule->tool, "operations__add", sizeof("operations__add"));
        } else {
            return false;
        }
    }
    if (json_object_object_get_ex(value, "requestId", &field)) {
        if (!json_object_is_type(field, json_type_int) && !mcp_string(value, "requestId", 256)) {
            return false;
        }
        rule->request_id = json_object_get(field);
    }
    memcpy(rule->id, id, strlen(id) + 1);
    if (contains) {
        memcpy(rule->contains, contains, strlen(contains) + 1);
    }
    rule->effect.value = (unsigned)parameter;
    return true;
}

static struct faults *empty_rules(void)
{
    struct faults *faults = calloc(1, sizeof(*faults));
    if (faults) {
        faults->references = 1;
    }
    return faults;
}

static struct faults *parse_rules(json_object *root, const struct route_config *routing, bool embedded)
{
    struct faults *faults = empty_rules();
    if (!faults) {
        return NULL;
    }
    json_object *rules = mcp_field(root, "rules", json_type_array);
    json_object *seed = NULL;
    bool ok = rules && json_object_array_length(rules) <= MAX_RULES &&
              (!embedded || json_object_object_length(root) == 1 + json_object_object_get_ex(root, "seed", &seed)) &&
              setting(root, "seed", 0, INT64_MAX, &faults->seed);
    for (size_t i = 0; ok && i < json_object_array_length(rules); i++) {
        struct fault_rule *rule = &faults->rules[faults->count++];
        json_object *entry = json_object_array_get_idx(rules, i);
        json_object *match = NULL;
        bool scoped = embedded || (routing->registry && json_object_object_get_ex(entry, "workflowMatch", &match));
        ok = parse_rule(rule, entry, scoped ? routing : NULL);
        for (size_t j = 0; ok && j < i; j++) {
            ok = strcmp(rule->id, faults->rules[j].id) != 0;
        }
    }
    if (!ok) {
        fault_free(faults);
        return NULL;
    }
    return faults;
}

struct faults *fault_load_snapshot(const struct route_config *routing, const struct route_document *document)
{
    json_object *root = mcp_parse(document->bytes, document->length);
    json_object *rules = mcp_field(root, "faults", json_type_object);
    struct faults *faults = parse_rules(rules, routing, true);
    json_object_put(root);
    return faults;
}

struct faults *fault_load(const struct route_config *routing, const struct route_document *document)
{
    const char *mode = getenv("MCPGUARD_FAULTS");
    const char *path = getenv("MCPGUARD_FAULT_CONFIG");
    struct faults *faults = NULL;
    if (routing->fault_rule_version[0]) {
        if (mode && !strcmp(mode, "on") && !path) {
            faults = fault_load_snapshot(routing, document);
        }
    } else if (!mode || !strcmp(mode, "off")) {
        return empty_rules();
    } else if (!strcmp(mode, "on") && path) {
        FILE *file = fopen(path, "rb");
        if (file) {
            unsigned char bytes[CONFIG_MAX + 1];
            size_t length = fread(bytes, 1, sizeof(bytes), file);
            json_object *root = !ferror(file) && length <= CONFIG_MAX ? mcp_parse(bytes, length) : NULL;
            fclose(file);
            faults = parse_rules(root, routing, false);
            json_object_put(root);
        }
    }
    if (!faults) {
        fputs("fault=disabled reason=invalid_fault_configuration\n", stderr);
        return NULL;
    }
    fault_activate(faults);
    fprintf(stderr, "fault=enabled seed=%" PRIu64 " rules=%zu\n", faults->seed, faults->count);
    return faults;
}

struct faults *fault_retain(struct faults *faults)
{
    faults->references++;
    return faults;
}

void fault_activate(struct faults *faults)
{
    faults->started = milliseconds();
}
void fault_free(struct faults *faults)
{
    if (faults && --faults->references == 0) {
        for (size_t i = 0; i < faults->count; i++) {
            json_object_put(faults->rules[i].request_id);
        }
        free(faults);
    }
}

uint64_t fault_sequence(struct faults *faults)
{
    return ++faults->sequence;
}

static bool read_workflow(struct fault_workflow *workflow, json_object *identity)
{
    static const char *const names[FAULT_WORKFLOW_FIELDS] = {
        "experimentId", "logicalTaskId", "logicalOperationId", "workflowStepId", "attemptId"
    };
    if (!json_object_is_type(identity, json_type_object)) {
        return false;
    }
    for (size_t i = 0; i < FAULT_WORKFLOW_FIELDS; i++) {
        const char *value = mcp_string(identity, names[i], sizeof(workflow->values[i]) - 1);
        if (!value || !*value ||
            strspn(value, "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-") != strlen(value)) {
            return false;
        }
        memcpy(workflow->values[i], value, strlen(value) + 1);
    }
    workflow->valid = true;
    return true;
}
void fault_workflow_read(struct fault_workflow *workflow, json_object *params)
{
    json_object *meta = mcp_field(params, "_meta", json_type_object);
    read_workflow(workflow, mcp_field(meta, "mcpguard.experiment", json_type_object));
}
static uint64_t stable_word(uint64_t seed, const struct fault_rule *rule, json_object *id,
                            const struct fault_workflow *workflow)
{
    uint64_t hash = UINT64_C(14695981039346656037) ^ seed;
    const char *texts[FAULT_WORKFLOW_FIELDS + 1] = {rule->id};
    size_t count = 2;
    if (rule->effect.workflow_key) {
        count = FAULT_WORKFLOW_FIELDS + 1;
        for (size_t i = 1; i < count; i++) {
            texts[i] = workflow->values[i - 1];
        }
    } else {
        texts[1] = json_object_to_json_string_ext(id, JSON_C_TO_STRING_PLAIN);
    }
    for (size_t i = 0; i < count; i++) {
        for (const unsigned char *c = (const unsigned char *)texts[i]; *c; c++) {
            hash = (hash ^ *c) * UINT64_C(1099511628211);
        }
        hash = (hash ^ 0xff) * UINT64_C(1099511628211);
    }
    hash ^= hash >> 30;
    hash *= UINT64_C(0xbf58476d1ce4e5b9);
    hash ^= hash >> 27;
    hash *= UINT64_C(0x94d049bb133111eb);
    return hash ^ (hash >> 31);
}

bool fault_pick(struct faults *faults, enum fault_direction direction, const char *tool,
                json_object *id, uint64_t sequence, json_object *message,
                const struct fault_workflow *workflow, struct fault_effect *effect)
{
    if (!faults->count) {
        return false;
    }
    uint64_t elapsed = milliseconds() - faults->started;
    for (size_t i = 0; i < faults->count; i++) {
        struct fault_rule *rule = &faults->rules[i];
        if (rule->direction != direction || (*rule->tool && strcmp(rule->tool, tool)) ||
            (rule->request_id && !json_object_equal(id, rule->request_id)) ||
            (rule->sequence && rule->sequence != sequence) || elapsed < rule->start ||
            elapsed > rule->end || rule->hits >= rule->limit ||
            (rule->effect.workflow_key && !workflow->valid) ||
            (rule->required_workflow.valid &&
             memcmp(rule->required_workflow.values, workflow->values, sizeof(workflow->values))) ||
            (rule->chance < 10000 && stable_word(faults->seed, rule, id, workflow) % 10000 >= rule->chance) ||
            (*rule->contains && (!message || !strstr(
                json_object_to_json_string_ext(message, JSON_C_TO_STRING_PLAIN), rule->contains)))) {
            continue;
        }
        rule->hits++;
        *effect = rule->effect;
        effect->rule_id = rule->id;
        effect->seed = faults->seed;
        fprintf(stderr, "fault=hit rule=%s tool=%s direction=%d action=%d sequence=%" PRIu64 " hits=%" PRIu64 "\n",
                rule->id, tool, (int)direction, (int)effect->action, sequence, rule->hits);
        return true;
    }
    return false;
}
