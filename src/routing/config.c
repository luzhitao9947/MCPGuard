#define _POSIX_C_SOURCE 200809L
#include "route_config.h"
#include "legacy.h"
#include "protocol.h"

#include <arpa/inet.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

static const struct route_binding classic[] = {
    {.server = "documents", .tool_count = 1, .tools = {{"documents__search", "search"}}},
    {.server = "operations", .tool_count = 1, .tools = {{"operations__add", "add"}}},
};
#define CLASSIC_COUNT (sizeof(classic) / sizeof(classic[0]))
static const char *const env_revisions[CLASSIC_COUNT] = {
    "MCPGUARD_DOCUMENTS_PROTOCOL", "MCPGUARD_OPERATIONS_PROTOCOL"
};

static bool read_protocol(const char *text, bool *legacy)
{
    if (!text || (strcmp(text, MCP_VERSION) && strcmp(text, LEGACY_VERSION))) {
        return false;
    }
    *legacy = !strcmp(text, LEGACY_VERSION);
    return true;
}

static bool read_upstream(struct route_config *config, json_object *item)
{
    if (!json_object_is_type(item, json_type_object) || json_object_object_length(item) != 3) {
        return false;
    }
    const char *id = mcp_string(item, "id", 32);
    unsigned index = 0;
    while (id && index < CLASSIC_COUNT && strcmp(id, classic[index].server)) {
        index++;
    }
    if (!id || index == CLASSIC_COUNT || config->ports[index]) {
        return false;
    }
    int64_t port = json_object_get_int64(mcp_field(item, "port", json_type_int));
    if (port < 1 || port > 65535 ||
        !read_protocol(mcp_string(item, "protocol", 32), &config->legacy_upstream[index])) {
        return false;
    }
    config->ports[index] = (unsigned)port;
    return true;
}

static bool server_id_valid(const char *id, size_t length)
{
    return id && length > 0 && length <= MCP_SERVER_ID_MAX &&
           id[0] >= 'a' && id[0] <= 'z' &&
           strspn(id, "abcdefghijklmnopqrstuvwxyz0123456789-") >= length;
}

bool route_registry_tool_name(const char *name)
{
    const char *delimiter = name ? strstr(name, "__") : NULL;
    return delimiter && strlen(name) <= MCP_NAME_MAX &&
           server_id_valid(name, (size_t)(delimiter - name)) && delimiter[2] &&
           strspn(delimiter + 2, "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-") ==
           strlen(delimiter + 2);
}

bool route_config_known_tool(const struct route_config *config, const char *name)
{
    if (!name || !*name) {
        return false;
    }
    for (size_t i = 0; i < MCP_UPSTREAMS_MAX; i++) {
        const struct route_binding *binding = &config->bindings[i];
        for (size_t j = 0; j < binding->tool_count; j++) {
            if (!strcmp(binding->tools[j].public_name, name)) {
                return true;
            }
        }
    }
    return false;
}

static const char *const effect_names[] = {
    [TOOL_EFFECT_UNKNOWN] = "UNKNOWN_EFFECT", [TOOL_READ_ONLY] = "READ_ONLY",
    [TOOL_IDEMPOTENT_WRITE] = "IDEMPOTENT_WRITE", [TOOL_NON_IDEMPOTENT_WRITE] = "NON_IDEMPOTENT_WRITE",
};

const char *route_effect_name(enum tool_effect effect)
{
    return effect_names[effect];
}

bool route_effect_requires_full(enum tool_effect effect)
{
    return effect == TOOL_IDEMPOTENT_WRITE || effect == TOOL_NON_IDEMPOTENT_WRITE;
}

static bool add_tool(struct route_binding *binding, json_object *value)
{
    enum tool_effect effect = TOOL_EFFECT_UNKNOWN;
    if (json_object_is_type(value, json_type_object)) {
        const char *declared = mcp_string(value, "effect", 32);
        if (!declared || json_object_object_length(value) != 2) {
            return false;
        }
        while ((size_t)effect < sizeof(effect_names) / sizeof(effect_names[0]) &&
               strcmp(declared, effect_names[effect])) {
            effect++;
        }
        if ((size_t)effect == sizeof(effect_names) / sizeof(effect_names[0])) {
            return false;
        }
        value = mcp_field(value, "name", json_type_string);
    }
    if (!json_object_is_type(value, json_type_string) || binding->tool_count == MCP_UPSTREAM_TOOLS_MAX) {
        return false;
    }
    size_t length = (size_t)json_object_get_string_len(value);
    const char *remote = json_object_get_string(value);
    if (!length || length > MCP_NAME_MAX || strlen(remote) != length) {
        return false;
    }
    for (size_t i = 0; i < binding->tool_count; i++) {
        if (!strcmp(binding->tools[i].upstream_name, remote)) {
            return false;
        }
    }
    char public_name[MCP_NAME_MAX + 1];
    int written = snprintf(public_name, sizeof(public_name), "%s__%s", binding->server, remote);
    if (written < 0 || (size_t)written >= sizeof(public_name) || !route_registry_tool_name(public_name)) {
        return false;
    }
    struct route_tool *tool = &binding->tools[binding->tool_count];
    memcpy(tool->public_name, public_name, (size_t)written + 1);
    memcpy(tool->upstream_name, remote, length + 1);
    tool->effect = effect;
    binding->tool_count++;
    return true;
}

bool route_pinned_address(const char *value)
{
    struct in_addr v4;
    struct in6_addr v6;
    if (inet_pton(AF_INET, value, &v4) == 1) {
        uint32_t address = ntohl(v4.s_addr);
        return (address >> 24) != 0 && (address >> 24) < 224 && (address >> 16) != 0xa9fe;
    }
    return inet_pton(AF_INET6, value, &v6) == 1 && !IN6_IS_ADDR_UNSPECIFIED(&v6) &&
           !IN6_IS_ADDR_LINKLOCAL(&v6) && !IN6_IS_ADDR_MULTICAST(&v6) && !IN6_IS_ADDR_V4MAPPED(&v6);
}

static bool parse_cidr(struct route_binding *binding, const char *text)
{
    const char *slash = strchr(text, '/');
    size_t size = slash ? (size_t)(slash - text) : 0;
    if (!size || size > MCP_UPSTREAM_IP_MAX || !slash[1] ||
        strspn(slash + 1, "0123456789") != strlen(slash + 1)) {
        return false;
    }
    char address[MCP_UPSTREAM_IP_MAX + 1];
    memcpy(address, text, size);
    address[size] = '\0';
    int family = strchr(address, ':') ? AF_INET6 : AF_INET;
    unsigned long width = strtoul(slash + 1, NULL, 10);
    unsigned bits = family == AF_INET ? 32 : 128;
    if (width < (family == AF_INET ? 8U : 32U) || width > bits ||
        inet_pton(family, address, binding->dns_network) != 1) {
        return false;
    }
    for (unsigned i = (unsigned)width; i < bits; i++) {
        if (binding->dns_network[i / 8] & (1U << (7U - i % 8))) {
            return false;
        }
    }
    binding->dns_family = family;
    binding->dns_prefix = (unsigned)width;
    strcpy(binding->dns_cidr, text);
    return true;
}

static bool tls_dns_name(const char *value)
{
    static const char alpha[] = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789";
    const char *suffix = strrchr(value, '.');
    if (!suffix || !suffix[1] || !strchr("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ", suffix[1])) {
        return false;
    }
    while (*value) {
        size_t length = strcspn(value, ".");
        if (!length || length > 63 || !strchr(alpha, value[0]) || !strchr(alpha, value[length - 1])) {
            return false;
        }
        for (size_t i = 1; i + 1 < length; i++) {
            if (!strchr(alpha, value[i]) && value[i] != '-') {
                return false;
            }
        }
        value += length;
        if (!*value) {
            return true;
        }
        value++;
    }
    return false;
}

static bool read_registry(struct route_config *config, json_object *item, size_t index)
{
    if (!json_object_is_type(item, json_type_object)) {
        return false;
    }
    const char *id = mcp_string(item, "id", MCP_SERVER_ID_MAX);
    json_object *single = NULL;
    json_object *multiple = NULL;
    bool has_single = json_object_object_get_ex(item, "tool", &single);
    bool has_multiple = json_object_object_get_ex(item, "tools", &multiple);
    json_object *budget = NULL;
    bool has_budget = json_object_object_get_ex(item, "tool_budget", &budget);
    int64_t tool_budget = has_budget ? json_object_get_int64(budget) : MCP_UPSTREAM_TOOLS_DEFAULT;
    int64_t port = json_object_get_int64(mcp_field(item, "port", json_type_int));
    json_object *limit = NULL;
    bool has_limit = json_object_object_get_ex(item, "max_active", &limit);
    json_object *cache = NULL;
    bool has_cache = json_object_object_get_ex(item, "catalog_cache_ms", &cache);
    json_object *https = NULL;
    bool has_https = json_object_object_get_ex(item, "https", &https);
    bool has_address = json_object_object_get_ex(item, "address", NULL);
    bool has_tls_name = json_object_object_get_ex(item, "tls_name", NULL);
    bool has_auth_env = json_object_object_get_ex(item, "auth_env", NULL);
    bool has_dns = json_object_object_get_ex(item, "dns_cidr", NULL);
    const char *address = mcp_string(item, "address", MCP_UPSTREAM_IP_MAX);
    const char *tls_name = mcp_string(item, "tls_name", MCP_UPSTREAM_TLS_NAME_MAX);
    const char *auth_env = mcp_string(item, "auth_env", MCP_UPSTREAM_AUTH_ENV_MAX);
    const char *dns_cidr = mcp_string(item, "dns_cidr", MCP_UPSTREAM_CIDR_MAX);
    if (json_object_object_length(item) != 4 + has_limit + has_cache + has_https + has_address + has_tls_name + has_budget +
        has_auth_env + has_dns ||
        !id || !server_id_valid(id, strlen(id)) || has_single == has_multiple ||
        port < 1 || port > 65535 ||
        !read_protocol(mcp_string(item, "protocol", 32), &config->legacy_upstream[index])) {
        return false;
    }
    if (has_budget && (!has_multiple || config->legacy_upstream[index] ||
        !json_object_is_type(budget, json_type_int) || tool_budget < 1 || tool_budget > MCP_UPSTREAM_TOOLS_MAX)) {
        return false;
    }
    if (has_https && !json_object_is_type(https, json_type_boolean)) {
        return false;
    }
    config->https_upstream[index] = json_object_get_boolean(https);
    const char auth_prefix[] = "MCPGUARD_UPSTREAM_TOKEN_";
    if (has_auth_env && (!config->https_upstream[index] || config->legacy_upstream[index] || !auth_env ||
        strncmp(auth_env, auth_prefix, sizeof(auth_prefix) - 1) ||
        !auth_env[sizeof(auth_prefix) - 1] || strspn(auth_env, "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_") != strlen(auth_env))) {
        return false;
    }
    if ((has_address && (!config->https_upstream[index] || !address || !route_pinned_address(address))) ||
        (has_dns && (has_address || !has_tls_name || !dns_cidr || !config->https_upstream[index] ||
                     config->legacy_upstream[index] || !parse_cidr(&config->bindings[index], dns_cidr))) ||
        (has_tls_name && ((!has_address && !has_dns) || !tls_name || !tls_dns_name(tls_name)))) {
        return false;
    }
    int64_t active = json_object_get_int64(limit);
    int64_t cache_ms = json_object_get_int64(cache);
    if (has_cache && (!json_object_is_type(cache, json_type_int) || cache_ms < 0 || cache_ms > 60000)) {
        return false;
    }
    if (has_limit && (!json_object_is_type(limit, json_type_int) || active < 1 || active > 64)) {
        return false;
    }
    for (size_t i = 0; i < index; i++) {
        if (config->ports[i] == (unsigned)port || !strcmp(config->bindings[i].server, id)) {
            return false;
        }
    }
    struct route_binding *binding = &config->bindings[index];
    memcpy(binding->server, id, strlen(id) + 1);
    if (address) {
        memcpy(binding->address, address, strlen(address) + 1);
    }
    if (tls_name) {
        memcpy(binding->tls_name, tls_name, strlen(tls_name) + 1);
    }
    if (auth_env) {
        memcpy(binding->auth_env, auth_env, strlen(auth_env) + 1);
    }
    if (has_single) {
        if (!add_tool(binding, single)) {
            return false;
        }
    } else {
        if (!json_object_is_type(multiple, json_type_array) || !json_object_array_length(multiple) ||
            json_object_array_length(multiple) > (uint64_t)tool_budget) {
            return false;
        }
        for (size_t i = 0; i < json_object_array_length(multiple); i++) {
            if (!add_tool(binding, json_object_array_get_idx(multiple, i))) {
                return false;
            }
        }
    }
    binding->max_active = (unsigned)active;
    binding->catalog_cache_ms = (unsigned)cache_ms;
    config->ports[index] = (unsigned)port;
    return true;
}

bool route_document_read(struct route_document *document, const char *path)
{
    int fd = open(path, O_RDONLY | O_NONBLOCK | O_CLOEXEC);
    if (fd < 0) {
        return false;
    }
    struct stat info;
    if (fstat(fd, &info) != 0 || !S_ISREG(info.st_mode)) {
        close(fd);
        return false;
    }
    FILE *file = fdopen(fd, "rb");
    if (!file) {
        close(fd);
        return false;
    }
    document->length = fread(document->bytes, 1, sizeof(document->bytes), file);
    bool ok = !ferror(file) && document->length <= MCP_ROUTE_CONFIG_BYTES;
    fclose(file);
    return ok;
}

bool route_config_parse(struct route_config *out, const struct route_document *document)
{
    if (document->length > MCP_ROUTE_CONFIG_BYTES) {
        return false;
    }
    struct route_config parsed = {0};
    struct route_config *config = &parsed;
    memcpy(config->bindings, classic, sizeof(classic));
    json_object *root = mcp_parse(document->bytes, document->length);
    const char *version = mcp_string(root, "config_version", sizeof(config->version) - 1);
    json_object *schema = mcp_field(root, "schema_version", json_type_int);
    json_object *upstreams = mcp_field(root, "upstreams", json_type_array);
    int64_t revision = json_object_get_int64(schema);
    json_object *policy = mcp_field(root, "policy", json_type_object);
    const char *policy_version = mcp_string(root, "policy_version", sizeof(config->policy_version) - 1);
    json_object *field = NULL;
    bool embedded = json_object_object_get_ex(root, "policy", &field) ||
                    json_object_object_get_ex(root, "policy_version", &field);
    bool policy_ok = !embedded || (revision == 2 && policy && policy_version && *policy_version &&
        strspn(policy_version, "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-") ==
        strlen(policy_version));
    bool has_catalog_version = json_object_object_get_ex(root, "catalog_version", &field);
    const char *catalog_version = mcp_string(root, "catalog_version", sizeof(config->catalog_version) - 1);
    bool catalog_ok = !has_catalog_version || (revision == 2 && catalog_version && *catalog_version &&
        strspn(catalog_version, "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-") ==
        strlen(catalog_version));
    bool embedded_faults = json_object_object_get_ex(root, "faults", &field) ||
                           json_object_object_get_ex(root, "fault_rule_version", &field);
    const char *fault_version = mcp_string(root, "fault_rule_version", sizeof(config->fault_rule_version) - 1);
    bool faults_ok = !embedded_faults || (revision == 2 && mcp_field(root, "faults", json_type_object) &&
        fault_version && *fault_version &&
        strspn(fault_version, "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-") ==
        strlen(fault_version));
    bool has_authorization = json_object_object_get_ex(root, "authorization", &field);
    json_object *authorization = mcp_field(root, "authorization", json_type_object);
    const char *auth_generation = mcp_string(authorization, "authorization_generation",
                                             sizeof(config->authorization_generation) - 1);
    bool auth_ok = !has_authorization || (revision == 2 && auth_generation && *auth_generation &&
        strspn(auth_generation, "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-") ==
        strlen(auth_generation));
    int expected_fields = 3 + 2 * embedded + has_catalog_version + 2 * embedded_faults + has_authorization;
    bool ok = policy_ok && catalog_ok && faults_ok && auth_ok && version && *version &&
        strspn(version, "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-") == strlen(version) &&
        json_object_object_length(root) == expected_fields && (revision == 1 || revision == 2) &&
        upstreams && json_object_array_length(upstreams) >= 1 &&
        json_object_array_length(upstreams) <= (revision == 2 ? MCP_UPSTREAMS_MAX : CLASSIC_COUNT);
    if (ok) {
        config->registry = revision == 2;
        if (config->registry) {
            memset(config->bindings, 0, sizeof(config->bindings));
        }
        memcpy(config->version, version, strlen(version) + 1);
        if (has_catalog_version) {
            memcpy(config->catalog_version, catalog_version, strlen(catalog_version) + 1);
        }
        if (embedded_faults) {
            memcpy(config->fault_rule_version, fault_version, strlen(fault_version) + 1);
        }
        if (embedded) {
            memcpy(config->policy_version, policy_version, strlen(policy_version) + 1);
        }
        if (has_authorization) {
            memcpy(config->authorization_generation, auth_generation, strlen(auth_generation) + 1);
        }
        for (size_t i = 0; ok && i < json_object_array_length(upstreams); i++) {
            json_object *item = json_object_array_get_idx(upstreams, i);
            ok = config->registry ? read_registry(config, item, i) : read_upstream(config, item);
        }
        ok = ok && config->ports[0] && config->ports[0] != config->ports[1];
    }
    json_object_put(root);
    if (ok) {
        *out = parsed;
    }
    return ok;
}

bool route_config_load(struct route_config *out, const char *file,
                       unsigned documents_port, unsigned operations_port,
                       struct route_document *document)
{
    struct route_config config = {.ports = {documents_port, operations_port}};
    memcpy(config.bindings, classic, sizeof(classic));
    for (unsigned i = 0; i < CLASSIC_COUNT; i++) {
        const char *revision = getenv(env_revisions[i]);
        if (revision && (file || !read_protocol(revision, &config.legacy_upstream[i]))) {
            fprintf(stderr, "conflicting or invalid setting: %s\n", env_revisions[i]);
            return false;
        }
    }
    if (file) {
        if (!route_document_read(document, file) || !route_config_parse(&config, document)) {
            fputs("route configuration is unreadable or invalid\n", stderr);
            return false;
        }
    }
    *out = config;
    return true;
}
