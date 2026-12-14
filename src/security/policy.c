#define _POSIX_C_SOURCE 200809L
#define PCRE2_CODE_UNIT_WIDTH 8
#include "baseline.h"
#include "legacy.h"
#include "principal.h"
#include "operation_ledger.h"
#include "route_config.h"

#include <openssl/crypto.h>
#include <openssl/sha.h>
#include <pcre2.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>
#include <unicode/uchar.h>
#include <unicode/unorm2.h>
#include <unicode/ustring.h>
#include <unicode/utf16.h>

#define MAX_RULES 16U
#define MAX_POLICY_BYTES 16384U
#define INSPECTION_NS INT64_C(20000000)
#define MAX_ADDITIONAL_CLIENTS 8U
#define TOKEN_DIGEST_HEX (SHA256_DIGEST_LENGTH * 2)

struct rule {
    char id[49];
    char tool[MCP_NAME_MAX + 1];
    enum security_scope scope;
    const char *action;
    pcre2_code *compiled;
    pcre2_match_data *match;
    size_t max_bytes;
};

struct security_policy {
    pcre2_match_context *match_context;
    const UNormalizer2 *normalizer;
    struct rule rules[MAX_RULES];
    size_t count;
    char buffered_tools[MCP_TOOLS_MAX][MCP_NAME_MAX + 1];
    size_t buffered_count;
    struct sink_rule sinks[MAX_RULES];
    size_t sink_count;
    unsigned rate;
#ifdef MCPGUARD_EXPERIMENT_RAW_PATTERN
    bool raw_pattern;
#endif
};

struct tool_rate {
    char name[MCP_NAME_MAX + 1];
    unsigned calls;
};

struct security {
    enum security_mode mode;
    const char *token;
    struct principal_store *principals;
    char client_digests[MAX_ADDITIONAL_CLIENTS][TOKEN_DIGEST_HEX + 1];
    size_t client_count;
    bool first_enroll;
    bool pin_history;
    int operation_ledger_lock;
    sqlite3 *db;
    struct security_policy *policy;
    struct tool_rate rates[MCP_TOOLS_MAX];
    size_t rate_count;
    int64_t rate_second;
};

static int64_t monotonic_ns(void)
{
    struct timespec now = {0};
    clock_gettime(CLOCK_MONOTONIC, &now);
    return (int64_t)now.tv_sec * INT64_C(1000000000) + now.tv_nsec;
}

static int deadline(pcre2_callout_block *callout, void *context)
{
    (void)callout;
    return monotonic_ns() >= *(const int64_t *)context ? PCRE2_ERROR_CALLOUT : 0;
}

static bool rule_id_valid(const char *id)
{
    return id && *id &&
           strspn(id, "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-") == strlen(id);
}

static bool parse_rule(struct rule *rule, json_object *value, const struct route_config *routing)
{
    const char *id = mcp_string(value, "id", 48);
    const char *action = mcp_string(value, "action", 16);
    const char *scope = mcp_string(value, "scope", 16);
    const char *pattern = mcp_string(value, "pattern", 512);
    const char *tool = mcp_string(value, "tool", MCP_NAME_MAX);
    json_object *field = NULL;
    if (!rule_id_valid(id) || !action || !scope ||
        (json_object_object_get_ex(value, "pattern", &field) && (!pattern || !*pattern)) ||
        (json_object_object_get_ex(value, "tool", &field) && !route_config_known_tool(routing, tool))) {
        return false;
    }
    if (!strcmp(scope, "catalog")) {
        rule->scope = SECURITY_CATALOG;
    } else if (!strcmp(scope, "arguments")) {
        rule->scope = SECURITY_ARGUMENTS;
    } else if (!strcmp(scope, "output")) {
        rule->scope = SECURITY_OUTPUT;
    } else {
        return false;
    }
    if (!strcmp(action, "DENY")) {
        rule->action = "DENY";
    } else if (!strcmp(action, "QUARANTINE")) {
        rule->action = "QUARANTINE";
    } else if (!strcmp(action, "AUDIT")) {
        rule->action = "AUDIT";
    } else {
        return false;
    }
    if (json_object_object_get_ex(value, "maxBytes", &field)) {
        int64_t bytes = json_object_get_int64(field);
        if (!json_object_is_type(field, json_type_int) || bytes < 1 || bytes > MCP_RESPONSE_MAX) {
            return false;
        }
        rule->max_bytes = (size_t)bytes;
    }
    if (!rule->max_bytes && !pattern) {
        return false;
    }
    memcpy(rule->id, id, strlen(id) + 1);
    if (tool) {
        memcpy(rule->tool, tool, strlen(tool) + 1);
    }
    if (pattern) {
        int error;
        PCRE2_SIZE offset;
        rule->compiled = pcre2_compile((PCRE2_SPTR)pattern, PCRE2_ZERO_TERMINATED,
                                      PCRE2_UTF | PCRE2_UCP | PCRE2_CASELESS | PCRE2_AUTO_CALLOUT |
                                      PCRE2_NEVER_BACKSLASH_C, &error, &offset, NULL);
        if (!rule->compiled) {
            return false;
        }
        rule->match = pcre2_match_data_create_from_pattern(rule->compiled, NULL);
        if (!rule->match) {
            return false;
        }
    }
    return true;
}

static bool parse_sinks(struct security_policy *policy, json_object *sinks, const struct route_config *routing)
{
    if (!json_object_is_type(sinks, json_type_array) || json_object_array_length(sinks) > MAX_RULES) {
        return false;
    }
    for (size_t i = 0; i < json_object_array_length(sinks); i++) {
        json_object *entry = json_object_array_get_idx(sinks, i);
        const char *tool = mcp_string(entry, "tool", MCP_NAME_MAX);
        const char *operation = mcp_string(entry, "operation", 24);
        const char *destination = mcp_string(entry, "destination", 64);
        const char *scope = mcp_string(entry, "dataScope", 64);
        int64_t max_bytes = json_object_get_int64(mcp_field(entry, "maxBytes", json_type_int));
        if (json_object_object_length(entry) != 5 || !route_config_known_tool(routing, tool) ||
            security_sink_rule(policy, tool) || !operation ||
            (strcmp(operation, "simulate_change") && strcmp(operation, "write_fixture") &&
             strcmp(operation, "send_fixture") && strcmp(operation, "run_experiment")) ||
            !rule_id_valid(destination) || !rule_id_valid(scope) || max_bytes < 1 || max_bytes > 4096) {
            return false;
        }
        struct sink_rule *rule = &policy->sinks[policy->sink_count++];
        memcpy(rule->tool, tool, strlen(tool) + 1);
        memcpy(rule->operation, operation, strlen(operation) + 1);
        memcpy(rule->destination, destination, strlen(destination) + 1);
        memcpy(rule->data_scope, scope, strlen(scope) + 1);
        rule->max_bytes = (size_t)max_bytes;
    }
    return true;
}
static bool parse_policy(struct security_policy *policy, json_object *root,
                         const struct route_config *routing, bool strict)
{
    json_object *rules = mcp_field(root, "rules", json_type_array);
    json_object *limit = NULL;
    bool ok = rules && json_object_array_length(rules) <= MAX_RULES;
    if (ok && json_object_object_get_ex(root, "callsPerSecond", &limit)) {
        int64_t rate = json_object_get_int64(limit);
        ok = json_object_is_type(limit, json_type_int) && rate >= 1 && rate <= 10000;
        if (ok) {
            policy->rate = (unsigned)rate;
        }
    }
    json_object *buffered = NULL;
    bool has_buffered = json_object_object_get_ex(root, "secureStreamTools", &buffered);
    if (has_buffered) {
        ok = ok && json_object_is_type(buffered, json_type_array) &&
             json_object_array_length(buffered) <= MCP_TOOLS_MAX;
        for (size_t i = 0; ok && i < json_object_array_length(buffered); i++) {
            json_object *entry = json_object_array_get_idx(buffered, i);
            const char *tool = json_object_is_type(entry, json_type_string) ? json_object_get_string(entry) : NULL;
            ok = tool && strlen(tool) == (size_t)json_object_get_string_len(entry) &&
                 route_config_known_tool(routing, tool) && !security_buffer_result(policy, tool);
            if (ok) {
                memcpy(policy->buffered_tools[policy->buffered_count++], tool, strlen(tool) + 1);
            }
        }
    }
    json_object *sinks = NULL;
    bool has_sinks = json_object_object_get_ex(root, "sinkRules", &sinks);
    if (has_sinks) {
        ok = ok && parse_sinks(policy, sinks, routing);
    }
    if (strict && ok && json_object_object_length(root) != 1 + (limit != NULL) + has_buffered + has_sinks) {
        ok = false;
    }
    for (size_t i = 0; ok && i < json_object_array_length(rules); i++) {
        struct rule *rule = &policy->rules[policy->count++];
        json_object *entry = json_object_array_get_idx(rules, i);
        json_object *field = NULL;
        int fields = 3 + json_object_object_get_ex(entry, "pattern", &field) +
            json_object_object_get_ex(entry, "maxBytes", &field) + json_object_object_get_ex(entry, "tool", &field);
        ok = (!strict || json_object_object_length(entry) == fields) && parse_rule(rule, entry, routing);
        for (size_t j = 0; ok && j < i; j++) {
            ok = strcmp(rule->id, policy->rules[j].id) != 0;
        }
    }
    return ok;
}

void security_policy_free(struct security_policy *policy)
{
    if (!policy) {
        return;
    }
    for (size_t i = 0; i < policy->count; i++) {
        pcre2_match_data_free(policy->rules[i].match);
        pcre2_code_free(policy->rules[i].compiled);
    }
    pcre2_match_context_free(policy->match_context);
    free(policy);
}

static struct security_policy *compile_policy(json_object *rules, const struct route_config *routing,
                                               bool strict)
{
    struct security_policy *policy = calloc(1, sizeof(*policy));
    if (!policy) {
        return NULL;
    }
    UErrorCode error = U_ZERO_ERROR;
    policy->normalizer = unorm2_getNFKCInstance(&error);
    policy->match_context = pcre2_match_context_create(NULL);
    if (U_FAILURE(error) || !policy->match_context || !parse_policy(policy, rules, routing, strict)) {
        security_policy_free(policy);
        return NULL;
    }
    pcre2_set_match_limit(policy->match_context, 50000);
    pcre2_set_depth_limit(policy->match_context, 128);
    pcre2_set_heap_limit(policy->match_context, 1024);
    return policy;
}

static struct security_policy *load_policy(const struct route_config *routing,
                                            const struct route_document *document, enum security_mode mode)
{
    const char *path = getenv("MCPGUARD_POLICY");
    bool embedded = routing->policy_version[0] != '\0';
    json_object *root = NULL;
    if (embedded && !path) {
        root = mcp_parse(document->bytes, document->length);
    } else if (!embedded && path && *path) {
        FILE *file = fopen(path, "rb");
        if (file) {
            unsigned char text[MAX_POLICY_BYTES + 1];
            size_t size = fread(text, 1, sizeof(text), file);
            if (!ferror(file) && size <= MAX_POLICY_BYTES) {
                root = mcp_parse(text, size);
            }
            fclose(file);
        }
    }
    json_object *rules = embedded ? mcp_field(root, "policy", json_type_object) : root;
    struct security_policy *policy = rules ? compile_policy(rules, routing, embedded) : NULL;
    json_object_put(root);
#ifdef MCPGUARD_EXPERIMENT_RAW_PATTERN
    if (policy) {
        policy->raw_pattern = mode == SECURITY_PATTERN;
    }
#else
    (void)mode;
#endif
    return policy;
}

struct security_policy *security_startup_policy(const struct security *security)
{
    return security->policy;
}

static bool valid_modes(const struct security *security, const struct security_policy *policy)
{
    const char *client = getenv("MCPGUARD_CLIENT_ID");
    const char *tenant = getenv("MCPGUARD_TENANT_ID");
    return (security->mode == SECURITY_FULL || (!policy->buffered_count && !policy->sink_count)) &&
        (!policy->sink_count || security->principals || (rule_id_valid(client) && strlen(client) <= 64 &&
                                (!tenant || (rule_id_valid(tenant) && strlen(tenant) <= 64))));
}

static bool same_sink_tools(const struct security_policy *previous, const struct security_policy *next)
{
    if (previous->sink_count != next->sink_count) {
        return false;
    }
    for (size_t i = 0; i < previous->sink_count; i++) {
        if (!security_sink_rule(next, previous->sinks[i].tool)) {
            return false;
        }
    }
    return true;
}
struct security_policy *security_reload_policy(const struct security *security, const struct route_config *routing,
                                               const struct route_document *document)
{
    struct security_policy *policy = load_policy(routing, document, security->mode);
    if (policy && (policy->rate != security->policy->rate ||
                   !valid_modes(security, policy) || !same_sink_tools(security->policy, policy))) {
        security_policy_free(policy);
        return NULL;
    }
    return policy;
}

static bool token_digest(const char *token, char output[TOKEN_DIGEST_HEX + 1])
{
    unsigned char digest[SHA256_DIGEST_LENGTH];
    if (!security_token_valid(token) || !SHA256((const unsigned char *)token, strlen(token), digest)) {
        return false;
    }
    static const char hex[] = "0123456789abcdef";
    for (size_t i = 0; i < sizeof(digest); i++) {
        output[2 * i] = hex[digest[i] >> 4];
        output[2 * i + 1] = hex[digest[i] & 15];
    }
    output[TOKEN_DIGEST_HEX] = '\0';
    return true;
}

static bool load_client_digests(struct security *security, const struct route_config *routing)
{
    const char *list = getenv("MCPGUARD_CLIENT_TOKEN_SHA256");
    if (!list) {
        return true;
    }
    if (security->mode != SECURITY_FULL || !routing->registry || !*list) {
        return false;
    }
    const char *excluded[] = {security->token, getenv("MCPGUARD_ADMIN_TOKEN"), getenv("MCPGUARD_ADMIN_READ_TOKEN")};
    for (;;) {
        size_t size = strcspn(list, ",");
        if (size != TOKEN_DIGEST_HEX || strspn(list, "0123456789abcdef") != size ||
            security->client_count == MAX_ADDITIONAL_CLIENTS) {
            return false;
        }
        for (size_t i = 0; i < sizeof(excluded) / sizeof(excluded[0]); i++) {
            char digest[TOKEN_DIGEST_HEX + 1];
            if (token_digest(excluded[i], digest) && !CRYPTO_memcmp(digest, list, size)) {
                return false;
            }
        }
        for (size_t i = 0; i < security->client_count; i++) {
            if (!CRYPTO_memcmp(security->client_digests[i], list, size)) {
                return false;
            }
        }
        memcpy(security->client_digests[security->client_count++], list, size);
        if (!list[size]) {
            return true;
        }
        list += size + 1;
    }
}

struct security *security_load(const struct route_config *routing, const struct route_document *document)
{
    struct security *security = calloc(1, sizeof(*security));
    if (!security) {
        return NULL;
    }
    security->operation_ledger_lock = -1;
    const char *mode = getenv("MCPGUARD_SECURITY");
    security->token = getenv("MCPGUARD_TOKEN");
    if (mode && !strcmp(mode, "pattern")) {
        security->mode = SECURITY_PATTERN;
    } else if (mode && !strcmp(mode, "full")) {
        security->mode = SECURITY_FULL;
    } else if (mode && strcmp(mode, "off")) {
        goto failed;
    }
    if ((security->token ? !security_token_valid(security->token) : security->mode != SECURITY_OFF) ||
        !load_client_digests(security, routing)) {
        goto failed;
    }
    const char *principals = getenv("MCPGUARD_PRINCIPALS_FILE");
    if (principals || routing->authorization_generation[0]) {
        if (security->mode != SECURITY_FULL || !routing->registry || security->client_count ||
            (principals && routing->authorization_generation[0])) {
            goto failed;
        }
        security->principals = principals ? principal_store_load(principals, routing) :
                                           security_snapshot_principals(routing, document);
        if (!security->principals) {
            goto failed;
        }
    }
    if (security->mode != SECURITY_OFF) {
        security->policy = load_policy(routing, document, security->mode);
        if (!security->policy || !valid_modes(security, security->policy)) {
            goto failed;
        }
    } else if (routing->policy_version[0]) {
        goto failed;
    }
    const char *first_trust = getenv("MCPGUARD_FIRST_TRUST");
    if (first_trust && (security->mode != SECURITY_FULL ||
        (strcmp(first_trust, "explicit") && strcmp(first_trust, "automatic")))) {
        goto failed;
    }
    security->first_enroll = !first_trust || !strcmp(first_trust, "automatic");
    if (security->mode == SECURITY_FULL) {
        security->db = baseline_open(getenv("MCPGUARD_BASELINES"));
        if (!security->db) {
            goto failed;
        }
        security->pin_history = baseline_has_history(security->db);
    }
    const char *ledger = getenv("MCPGUARD_OPERATION_LEDGER");
    if (ledger && strcmp(ledger, "off")) {
        if (strcmp(ledger, "on") || !security->db || !security->principals ||
            (security->operation_ledger_lock = operation_ledger_open(security->db)) < 0) {
            goto failed;
        }
    }
    return security;

failed:
    fputs("security=DENY reason=invalid_security_configuration\n", stderr);
    security_free(security);
    return NULL;
}

void security_free(struct security *security)
{
    if (!security) {
        return;
    }
    security_policy_free(security->policy);
    free(security->principals);
    sqlite3_close(security->db);
    if (security->operation_ledger_lock >= 0) {
        close(security->operation_ledger_lock);
    }
    free(security);
}

enum security_mode security_mode(const struct security *security)
{
    return security->mode;
}

bool security_requires_token(const struct security *security)
{
    return security->token != NULL;
}

bool security_operations_enabled(const struct security *security)
{
    return security->operation_ledger_lock >= 0;
}

bool security_has_principals(const struct security *security)
{
    return security->principals != NULL;
}

const char *security_record_operation(const struct security *security, const struct operation_entry *entry)
{
    return security_operations_enabled(security) ? operation_ledger_record(security->db, entry) : "operation_ledger_unavailable";
}

bool security_token_valid(const char *token)
{
    size_t length = token ? strlen(token) : 0;
    return length >= 32 && length <= 256 &&
           strspn(token, "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._~-") == length;
}

bool security_token_matches(const char *token, const char *header)
{
    return token && header && !strncmp(header, "Bearer ", 7) &&
           strlen(header + 7) == strlen(token) &&
           CRYPTO_memcmp(header + 7, token, strlen(token)) == 0;
}

bool security_authorized(const struct security *security, const char *header)
{
    return !security->token || security_token_matches(security->token, header);
}

bool security_modern_authorized(const struct security *security, const char *header)
{
    if (security->principals) {
        return principal_store_match(security->principals, header) != NULL;
    }
    if (security_authorized(security, header)) {
        return true;
    }
    char digest[TOKEN_DIGEST_HEX + 1];
    if (!security->client_count || !header || strncmp(header, "Bearer ", 7) || !token_digest(header + 7, digest)) {
        return false;
    }
    bool match = false;
    for (size_t i = 0; i < security->client_count; i++) {
        match |= !CRYPTO_memcmp(digest, security->client_digests[i], TOKEN_DIGEST_HEX);
    }
    return match;
}

bool security_authenticate(const struct security *security, const struct principal_store *snapshot,
                           const char *header, bool legacy,
                           const struct security_principal **principal)
{
    *principal = NULL;
    const struct principal_store *store = snapshot ? snapshot : security->principals;
    if (store) {
        if (!legacy) {
            *principal = principal_store_match(store, header);
        }
        return *principal != NULL;
    }
    return legacy ? security_authorized(security, header) : security_modern_authorized(security, header);
}
bool security_policy_matches_routes(const struct security *security, const struct route_config *routing)
{
    const struct security_policy *policy = security->policy;
    for (size_t i = 0; policy && i < policy->count; i++) {
        const char *tool = policy->rules[i].tool;
        if (*tool && !route_config_known_tool(routing, tool)) {
            return false;
        }
    }
    for (size_t i = 0; policy && i < policy->buffered_count; i++) {
        if (!route_config_known_tool(routing, policy->buffered_tools[i])) {
            return false;
        }
    }
    for (size_t i = 0; policy && i < policy->sink_count; i++) {
        if (!route_config_known_tool(routing, policy->sinks[i].tool)) {
            return false;
        }
    }
    return true;
}

const struct sink_rule *security_sink_rule(const struct security_policy *policy, const char *tool)
{
    for (size_t i = 0; policy && i < policy->sink_count; i++) {
        if (!strcmp(tool, policy->sinks[i].tool)) {
            return &policy->sinks[i];
        }
    }
    return NULL;
}

bool security_sink_authorized(const struct sink_rule *rule, json_object *arguments)
{
    const char *operation = mcp_string(arguments, "operation", 24);
    const char *destination = mcp_string(arguments, "destination", 64);
    const char *scope = mcp_string(arguments, "dataScope", 64);
    size_t length = 0;
    return json_object_object_length(arguments) == 3 && operation && !strcmp(operation, rule->operation) &&
           destination && !strcmp(destination, rule->destination) && scope && !strcmp(scope, rule->data_scope) &&
           json_object_to_json_string_length(arguments, JSON_C_TO_STRING_PLAIN, &length) && length <= rule->max_bytes;
}

bool security_buffer_result(const struct security_policy *policy, const char *tool)
{
    for (size_t i = 0; policy && i < policy->buffered_count; i++) {
        if (!strcmp(tool, policy->buffered_tools[i])) {
            return true;
        }
    }
    return false;
}

bool security_first_enroll(const struct security *security)
{
    return security->first_enroll;
}

bool security_rate(struct security *security, const char *tool)
{
    if (!security->policy->rate) {
        return true;
    }
    int64_t second = monotonic_ns() / INT64_C(1000000000);
    if (security->rate_second != second) {
        security->rate_second = second;
        security->rate_count = 0;
    }
    size_t slot = 0;
    while (slot < security->rate_count && strcmp(security->rates[slot].name, tool)) {
        slot++;
    }
    if (slot == security->rate_count) {
        if (slot == MCP_TOOLS_MAX) {
            return false;
        }
        memcpy(security->rates[slot].name, tool, strlen(tool) + 1);
        security->rates[slot].calls = 0;
        security->rate_count++;
    }
    if (security->rates[slot].calls >= security->policy->rate) {
        return false;
    }
    security->rates[slot].calls++;
    return true;
}
static char *normalize(const UNormalizer2 *normalizer, const char *text, size_t length,
                       int32_t *out_length)
{
    UChar *source = malloc((length + 1) * sizeof(*source));
    if (!source) {
        return NULL;
    }
    UErrorCode error = U_ZERO_ERROR;
    int32_t source_length = 0;
    u_strFromUTF8(source, (int32_t)length + 1, &source_length, text, (int32_t)length, &error);
    int32_t capacity = 0;
    if (U_SUCCESS(error)) {
        capacity = unorm2_normalize(normalizer, source, source_length, NULL, 0, &error);
    }
    if ((U_FAILURE(error) && error != U_BUFFER_OVERFLOW_ERROR) || capacity > (int32_t)MCP_RESPONSE_MAX) {
        free(source);
        return NULL;
    }
    UChar *normalized = malloc(((size_t)capacity + 1) * sizeof(*normalized));
    error = U_ZERO_ERROR;
    if (normalized) {
        unorm2_normalize(normalizer, source, source_length, normalized, capacity + 1, &error);
    }
    free(source);
    if (!normalized || U_FAILURE(error)) {
        free(normalized);
        return NULL;
    }
    int32_t kept = 0;
    for (int32_t i = 0; i < capacity;) {
        int32_t begin = i;
        U16_FWD_1(normalized, i, capacity);
        UChar32 code = normalized[begin];
        if (i - begin == 2) {
            code = U16_GET_SUPPLEMENTARY(normalized[begin], normalized[begin + 1]);
        }
        if (!u_hasBinaryProperty(code, UCHAR_DEFAULT_IGNORABLE_CODE_POINT)) {
            while (begin < i) {
                normalized[kept++] = normalized[begin++];
            }
        }
    }
    char *output = malloc((size_t)kept * 3 + 1);
    if (output) {
        u_strToUTF8(output, kept * 3 + 1, out_length, normalized, kept, &error);
    }
    free(normalized);
    if (U_FAILURE(error)) {
        free(output);
        return NULL;
    }
    return output;
}

/* Returns 1 for a match, 0 for no match, and -1 when inspection cannot finish. */
static int inspect_text(struct security_policy *policy, const struct rule *rule, const char *text,
                        size_t length, int64_t limit)
{
    if (monotonic_ns() >= limit) {
        return -1;
    }
    if (rule->max_bytes && length > rule->max_bytes) {
        return 1;
    }
    if (!rule->compiled) {
        return 0;
    }
#ifdef MCPGUARD_EXPERIMENT_RAW_PATTERN
    if (policy->raw_pattern) {
        int result = pcre2_match(rule->compiled, (PCRE2_SPTR)text, length, 0, 0,
                                 rule->match, policy->match_context);
        return result >= 0 ? 1 : result == PCRE2_ERROR_NOMATCH ? 0 : -1;
    }
#endif
    int32_t normalized_length = 0;
    char *normalized = normalize(policy->normalizer, text, length, &normalized_length);
    if (!normalized) {
        return -1;
    }
    int result = pcre2_match(rule->compiled, (PCRE2_SPTR)normalized, (size_t)normalized_length,
                             0, 0, rule->match, policy->match_context);
    free(normalized);
    return result >= 0 ? 1 : result == PCRE2_ERROR_NOMATCH ? 0 : -1;
}

static int inspect_value(struct security_policy *policy, const struct rule *rule, json_object *value,
                         int64_t limit)
{
    if (json_object_is_type(value, json_type_string)) {
        return inspect_text(policy, rule, json_object_get_string(value),
                            (size_t)json_object_get_string_len(value), limit);
    }
    if (json_object_is_type(value, json_type_object)) {
        json_object_object_foreach(value, key, child) {
            int hit = inspect_text(policy, rule, key, strlen(key), limit);
            if (hit == 0) {
                hit = inspect_value(policy, rule, child, limit);
            }
            if (hit != 0) {
                return hit;
            }
        }
    }
    if (json_object_is_type(value, json_type_array)) {
        for (size_t i = 0; i < json_object_array_length(value); i++) {
            int hit = inspect_value(policy, rule, json_object_array_get_idx(value, i), limit);
            if (hit != 0) {
                return hit;
            }
        }
    }
    return 0;
}

const char *security_inspect(struct security_policy *policy, enum security_scope scope,
                             const char *tool, json_object *value)
{
    if (!policy || !policy->count) {
        return NULL;
    }
    int64_t limit = monotonic_ns() + INSPECTION_NS;
    pcre2_set_callout(policy->match_context, deadline, &limit);
    const char *reason = NULL;
    for (size_t i = 0; i < policy->count; i++) {
        const struct rule *rule = &policy->rules[i];
        if (rule->scope != scope || (*rule->tool && strcmp(rule->tool, tool))) {
            continue;
        }
        int hit = inspect_value(policy, rule, value, limit);
        if (hit != 0) {
            fprintf(stderr, "security=%s tool=%s scope=%d rule=%s\n",
                    hit < 0 ? "DENY" : rule->action, tool, (int)scope, rule->id);
            if (hit < 0 || strcmp(rule->action, "AUDIT")) {
                reason = hit < 0 ? "inspection_budget" : rule->id;
                break;
            }
        }
    }
    pcre2_set_callout(policy->match_context, NULL, NULL);
    return reason;
}

bool security_pin_prepare(struct security_pin *pin, const struct security *security,
                          const struct route_config *routing, size_t index,
                          const char *name, json_object *definition, bool enroll)
{
    bool valid = true;
    if (routing->registry) {
        const char *server = routing->bindings[index].server;
        const char *protocol = routing->legacy_upstream[index] ? LEGACY_VERSION : MCP_VERSION;
        char binding[560];
        const struct route_binding *route = &routing->bindings[index];
        enum tool_effect effect = TOOL_EFFECT_UNKNOWN;
        for (size_t i = 0; i < route->tool_count; i++) {
            if (!strcmp(route->tools[i].public_name, name)) {
                effect = route->tools[i].effect;
                break;
            }
        }
        snprintf(binding, sizeof(binding), "%s:%u:%s%s%s%s%s%s%s%s%s%s%s%s", server, routing->ports[index], protocol,
                 routing->https_upstream[index] ? ":https" : "", route->address[0] ? ":" : "", route->address,
                 route->tls_name[0] ? ":" : "", route->tls_name, route->auth_env[0] ? ":auth=" : "", route->auth_env,
                 route->dns_cidr[0] ? ":cidr=" : "", route->dns_cidr,
                 effect == TOOL_EFFECT_UNKNOWN ? "" : ":effect=",
                 effect == TOOL_EFFECT_UNKNOWN ? "" : route_effect_name(effect));
        snprintf(pin->key, sizeof(pin->key), "@registry/%s", name);
        valid = !definition || tool_route_digest(definition, binding, pin->digest);
    } else {
        snprintf(pin->key, sizeof(pin->key), "%s", name);
        pin->port = routing->ports[index];
        pin->enroll = enroll;
        valid = !definition || tool_digest(definition, pin->digest);
    }
    if (valid && definition && security->pin_history) {
        pin->record_sections = true;
        for (size_t i = 0; valid && i < PIN_SECTION_COUNT; i++) {
            json_object *part = NULL;
            if (json_object_object_get_ex(definition, pin_section_names[i], &part)) {
                valid = tool_digest(part, pin->sections.digests[i]);
            }
        }
    }
    if (!valid) {
        pin->key[0] = '\0';
    }
    return valid;
}

const char *security_pin_check(struct security *security, const struct security_pin *pin)
{
    return pin->key[0] ? baseline_observe_pin(security->db, pin) : NULL;
}
json_object *security_error(json_object *id, const char *reason)
{
    json_object *data = json_object_new_object();
    json_object_object_add(data, "reason", json_object_new_string(reason));
    return mcp_error(id, -32603, "Gateway policy blocked the operation", data);
}
