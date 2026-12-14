#include "mrtr.h"
#include "protocol.h"
#include "route_config.h"
#include "security.h"

#include <curl/curl.h>
#include <openssl/crypto.h>
#include <openssl/rand.h>
#include <openssl/sha.h>
#include <stdlib.h>
#include <string.h>

enum { MAX_ARGUMENTS = 4096, MAX_INPUTS = 4096, MAX_INPUT_REQUESTS = 4,
       MAX_STATE = 1024, MAX_ROUNDS = 3, MAX_URL = 1024 };

struct mrtr_ticket {
    char handle[MCP_MRTR_HANDLE_BYTES];
    unsigned char principal[MCP_MRTR_PRINCIPAL_BYTES];
    const struct mrtr_rule *rule;
    uint64_t expires, deadline;
    json_object *arguments, *id, *state, *inputs;
    unsigned round;
};

struct mrtr_store {
    unsigned pending;
    struct mrtr_ticket tickets[MCP_MRTR_TICKETS];
};

void mrtr_release(struct mrtr_ticket *ticket)
{
    if (!ticket) {
        return;
    }
    json_object_put(ticket->arguments);
    json_object_put(ticket->id);
    json_object_put(ticket->state);
    json_object_put(ticket->inputs);
    memset(ticket, 0, sizeof(*ticket));
}

static unsigned limit(json_object *object, const char *field, unsigned fallback, unsigned maximum)
{
    json_object *member = NULL;
    if (!json_object_object_get_ex(object, field, &member)) {
        return fallback;
    }
    int64_t value = json_object_get_int64(member);
    return json_object_is_type(member, json_type_int) && value > 0 && (uint64_t)value <= maximum ?
        (unsigned)value : 0;
}

const struct mrtr_rule *mrtr_rule_find(const struct mrtr_config *config, const char *name)
{
    for (unsigned i = 0; name && i < config->count; i++) {
        if (!strcmp(config->rules[i].name, name)) {
            return &config->rules[i];
        }
    }
    return NULL;
}

static bool read_rule(struct mrtr_config *config, json_object *entry)
{
    const char *name = mcp_string(entry, "tool", MCP_NAME_MAX);
    if (!name || !*name || mrtr_rule_find(config, name)) {
        return false;
    }
    struct mrtr_rule *rule = &config->rules[config->count];
    json_object_object_foreach(entry, key, value) {
        if (!strcmp(key, "forms")) {
            if (!json_object_is_type(value, json_type_boolean)) {
                return false;
            }
            rule->forms = json_object_get_boolean(value);
        } else if (!strcmp(key, "url")) {
            const char *url = mcp_string(entry, key, MAX_URL);
            if (!mrtr_url_valid(url)) {
                return false;
            }
            strcpy(rule->url, url);
        } else if (strcmp(key, "tool") && strcmp(key, "ttl_ms") && strcmp(key, "operation_ms") &&
                   strcmp(key, "rounds") && strcmp(key, "pending") && strcmp(key, "per_client")) {
            return false;
        }
    }
    rule->pending = limit(entry, "pending", config->pending, config->pending);
    rule->per_client = limit(entry, "per_client", rule->pending < 4 ? rule->pending : 4, rule->pending);
    rule->ttl_ms = limit(entry, "ttl_ms", 30000, 120000);
    rule->operation_ms = limit(entry, "operation_ms", 120000, 120000);
    rule->rounds = limit(entry, "rounds", MAX_ROUNDS, MAX_ROUNDS);
    if (!rule->pending || !rule->per_client || !rule->ttl_ms || !rule->operation_ms || !rule->rounds) {
        return false;
    }
    strcpy(rule->name, name);
    config->count++;
    return true;
}

bool mrtr_config_read(struct mrtr_config *config, const char *path)
{
    struct route_document document;
    if (!route_document_read(&document, path)) {
        return false;
    }
    json_object *root = mcp_parse(document.bytes, document.length);
    json_object *rules = mcp_field(root, "tools", json_type_array);
    size_t count = rules ? json_object_array_length(rules) : 0;
    config->pending = limit(root, "pending", MCP_MRTR_TICKETS, MCP_MRTR_TICKETS);
    bool ok = count && count <= MCP_MRTR_RULES && config->pending &&
        json_object_object_length(root) == (json_object_object_get_ex(root, "pending", NULL) ? 2 : 1);
    for (size_t i = 0; ok && i < count; i++) {
        ok = read_rule(config, json_object_array_get_idx(rules, i));
    }
    json_object_put(root);
    return ok;
}

struct mrtr_store *mrtr_open(unsigned pending)
{
    struct mrtr_store *store = calloc(1, sizeof(*store));
    if (store) {
        store->pending = pending;
    }
    return store;
}

void mrtr_clear(struct mrtr_store *store)
{
    for (size_t i = 0; store && i < store->pending; i++) {
        if (store->tickets[i].expires) {
            mrtr_release(&store->tickets[i]);
        }
    }
}

void mrtr_close(struct mrtr_store *store)
{
    mrtr_clear(store);
    free(store);
}

bool mrtr_principal(const char *authorization, unsigned char output[MCP_MRTR_PRINCIPAL_BYTES])
{
    const char *token = authorization ? strchr(authorization, ' ') : NULL;
    return token && token[1] && SHA256((const unsigned char *)token + 1, strlen(token + 1), output) != NULL;
}

bool mrtr_url_valid(const char *url)
{
    if (!url || strncmp(url, "https://", 8) || !url[8] || url[8] == '/' || strlen(url) > MAX_URL || strpbrk(url, "?#\\")) {
        return false;
    }
    for (const unsigned char *c = (const unsigned char *)url; *c; c++) {
        if (*c <= 0x20 || *c >= 0x7f) {
            return false;
        }
    }
    CURLU *parsed = curl_url();
    char *host = NULL;
    bool ok = parsed && curl_url_set(parsed, CURLUPART_URL, url, CURLU_DISALLOW_USER) == CURLUE_OK &&
              curl_url_get(parsed, CURLUPART_HOST, &host, 0) == CURLUE_OK && host && *host;
    curl_free(host);
    curl_url_cleanup(parsed);
    return ok;
}

enum input_mode { INPUT_INVALID, INPUT_FORM, INPUT_URL };

static enum input_mode input_request(const char *identifier, json_object *value, json_object **requested_schema)
{
    size_t length = strlen(identifier);
    if (!length || length > 48 || strspn(identifier, "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-") != length) {
        return INPUT_INVALID;
    }
    const char *method = mcp_string(value, "method", 32);
    json_object *params = mcp_field(value, "params", json_type_object);
    const char *mode = mcp_string(params, "mode", 8);
    const char *message = mcp_string(params, "message", 512);
    if (!method || strcmp(method, "elicitation/create") || !mode || !message || !*message ||
        json_object_object_length(value) != 2 || json_object_object_length(params) != 3) {
        return INPUT_INVALID;
    }
    if (!strcmp(mode, "url")) {
        return mcp_string(params, "url", MAX_URL) ? INPUT_URL : INPUT_INVALID;
    }
    json_object *schema = mcp_field(params, "requestedSchema", json_type_object);
    const char *type = mcp_string(schema, "type", 16);
    json_object *additional = mcp_field(schema, "additionalProperties", json_type_boolean);
    json_object *properties = mcp_field(schema, "properties", json_type_object);
    if (strcmp(mode, "form") || !type || strcmp(type, "object") || !additional || json_object_get_boolean(additional) ||
        !properties || json_object_object_length(properties) > 8 || !security_schema_supported(schema)) {
        return INPUT_INVALID;
    }
    json_object_object_foreach(properties, field, definition) {
        (void)field;
        const char *property = mcp_string(definition, "type", 16);
        if (!property || (strcmp(property, "boolean") && strcmp(property, "string") && strcmp(property, "integer") &&
                          strcmp(property, "number"))) {
            return INPUT_INVALID;
        }
    }
    *requested_schema = schema;
    return INPUT_FORM;
}

bool mrtr_input_required(json_object *response, json_object *id, bool forms, const char *approved_url)
{
    json_object *actual_id = NULL;
    const char *rpc = mcp_string(response, "jsonrpc", 3);
    if (!rpc || strcmp(rpc, "2.0") || !json_object_object_get_ex(response, "id", &actual_id) ||
        !json_object_equal(id, actual_id) || json_object_object_get_ex(response, "error", NULL)) {
        return false;
    }
    json_object *result = mcp_field(response, "result", json_type_object);
    const char *kind = mcp_string(result, "resultType", 32);
    json_object *state = NULL;
    bool has_state = json_object_object_get_ex(result, "requestState", &state);
    if (!kind || strcmp(kind, "input_required") || (has_state &&
        (!json_object_is_type(state, json_type_string) || json_object_get_string_len(state) > MAX_STATE))) {
        return false;
    }
    if (json_object_object_get_ex(result, "inputRequests", NULL)) {
        json_object *inputs = mcp_field(result, "inputRequests", json_type_object);
        size_t bytes = 0;
        int count = inputs ? json_object_object_length(inputs) : 0;
        if (count < 1 || count > MAX_INPUT_REQUESTS ||
            !json_object_to_json_string_length(inputs, JSON_C_TO_STRING_PLAIN, &bytes) || bytes > MAX_INPUTS) {
            return false;
        }
        json_object_object_foreach(inputs, identifier, elicitation) {
            json_object *schema = NULL;
            enum input_mode mode = input_request(identifier, elicitation, &schema);
            if (mode == INPUT_FORM && forms) {
                continue;
            }
            if (mode == INPUT_URL && approved_url) {
                const char *url = mcp_string(mcp_field(elicitation, "params", json_type_object), "url", MAX_URL);
                if (url && !strcmp(url, approved_url)) {
                    continue;
                }
            }
            return false;
        }
        return true;
    }
    return has_state;
}

static void purge(struct mrtr_store *store, uint64_t now)
{
    for (size_t i = 0; i < store->pending; i++) {
        if (store->tickets[i].expires && now >= store->tickets[i].expires) {
            mrtr_release(&store->tickets[i]);
        }
    }
}

struct mrtr_ticket *mrtr_reserve(struct mrtr_store *store, const struct mrtr_rule *rule, uint64_t now,
                                 const unsigned char principal[MCP_MRTR_PRINCIPAL_BYTES])
{
    purge(store, now);
    struct mrtr_ticket *ticket = NULL;
    unsigned tool_used = 0, client_used = 0;
    for (size_t i = 0; i < store->pending; i++) {
        struct mrtr_ticket *item = &store->tickets[i];
        if (!item->rule && !ticket) {
            ticket = item;
        } else if (item->rule == rule) {
            tool_used++;
            client_used += CRYPTO_memcmp(item->principal, principal, sizeof(item->principal)) == 0;
        }
    }
    if (!ticket || tool_used >= rule->pending || client_used >= rule->per_client) {
        return NULL;
    }
    ticket->rule = rule;
    memcpy(ticket->principal, principal, sizeof(ticket->principal));
    return ticket;
}

json_object *mrtr_issue(struct mrtr_store *store, struct mrtr_ticket *ticket, uint64_t now, json_object *arguments,
                        json_object *id, json_object *state, json_object *inputs, unsigned round, uint64_t deadline)
{
    size_t bytes = 0;
    unsigned char random[16];
    if (!ticket || (!state && !inputs) || round >= ticket->rule->rounds || (deadline && now >= deadline) ||
        (arguments && (!json_object_to_json_string_length(arguments, JSON_C_TO_STRING_PLAIN, &bytes) ||
                       bytes > MAX_ARGUMENTS)) || RAND_bytes(random, (int)sizeof(random)) != 1) {
        return NULL;
    }
    static const char hex[] = "0123456789abcdef";
    for (size_t i = 0; i < sizeof(random); i++) {
        ticket->handle[i * 2] = hex[random[i] >> 4];
        ticket->handle[i * 2 + 1] = hex[random[i] & 15];
    }
    for (size_t i = 0; i < store->pending; i++) {
        if (store->tickets[i].expires && !strcmp(store->tickets[i].handle, ticket->handle)) {
            return NULL;
        }
    }
    json_object *response = json_object_new_object();
    json_object *result = json_object_new_object();
    if (!response || !result) {
        json_object_put(response);
        json_object_put(result);
        return NULL;
    }
    json_object_object_add(response, "jsonrpc", json_object_new_string("2.0"));
    json_object_object_add(response, "id", json_object_get(id));
    json_object_object_add(response, "result", result);
    json_object_object_add(result, "resultType", json_object_new_string("input_required"));
    json_object_object_add(result, "requestState", json_object_new_string(ticket->handle));
    if (inputs) {
        json_object_object_add(result, "inputRequests", json_object_get(inputs));
    }
    ticket->deadline = deadline;
    ticket->expires = now + (uint64_t)ticket->rule->ttl_ms * 1000000;
    if (deadline && ticket->expires > deadline) {
        ticket->expires = deadline;
    }
    ticket->arguments = json_object_get(arguments);
    ticket->id = json_object_get(id);
    ticket->state = json_object_get(state);
    ticket->inputs = json_object_get(inputs);
    ticket->round = round + 1;
    return response;
}

static bool valid_answer(enum input_mode mode, json_object *schema, json_object *answer)
{
    const char *action = mcp_string(answer, "action", 8);
    if (!action) {
        return false;
    }
    if (!strcmp(action, "accept")) {
        if (mode == INPUT_URL) {
            return json_object_object_length(answer) == 1;
        }
        json_object *content = mcp_field(answer, "content", json_type_object);
        return json_object_object_length(answer) == 2 && content && security_schema_matches(schema, content);
    }
    return (!strcmp(action, "decline") || !strcmp(action, "cancel")) && json_object_object_length(answer) == 1;
}

static bool valid_answers(json_object *inputs, json_object *answers, bool forms, bool urls)
{
    if (!inputs) {
        return !answers;
    }
    size_t length = 0;
    if (!answers || json_object_object_length(answers) != json_object_object_length(inputs) ||
        !json_object_to_json_string_length(answers, JSON_C_TO_STRING_PLAIN, &length) || length > MAX_INPUTS) {
        return false;
    }
    json_object_object_foreach(inputs, identifier, value) {
        json_object *schema = NULL;
        enum input_mode mode = input_request(identifier, value, &schema);
        if (mode == INPUT_INVALID || (mode == INPUT_FORM && !forms) || (mode == INPUT_URL && !urls) ||
            !valid_answer(mode, schema, mcp_field(answers, identifier, json_type_object))) {
            return false;
        }
    }
    return true;
}

bool mrtr_consume(struct mrtr_store *store, const struct mrtr_rule *rule, uint64_t now,
                          const unsigned char principal[MCP_MRTR_PRINCIPAL_BYTES],
                          const char *handle, json_object *arguments, json_object *id, json_object *answers,
                          bool forms, bool urls, json_object **state, unsigned *round, uint64_t *expires, uint64_t *deadline)
{
    if (!store || !handle || strlen(handle) != MCP_MRTR_HANDLE_BYTES - 1) {
        return false;
    }
    purge(store, now);
    for (size_t i = 0; i < store->pending; i++) {
        struct mrtr_ticket *ticket = &store->tickets[i];
        if (ticket->expires && ticket->rule == rule && !CRYPTO_memcmp(ticket->handle, handle, MCP_MRTR_HANDLE_BYTES - 1) &&
            !CRYPTO_memcmp(ticket->principal, principal, MCP_MRTR_PRINCIPAL_BYTES) &&
            !json_object_equal(ticket->id, id) && json_object_equal(ticket->arguments, arguments) &&
            valid_answers(ticket->inputs, answers, forms, urls)) {
            *state = json_object_get(ticket->state);
            *round = ticket->round;
            *expires = ticket->expires;
            *deadline = ticket->deadline;
            mrtr_release(ticket);
            return true;
        }
    }
    return false;
}
