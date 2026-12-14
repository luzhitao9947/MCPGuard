#include "principal.h"
#include "route_config.h"

#include <openssl/crypto.h>
#include <openssl/sha.h>
#include <stdlib.h>
#include <string.h>

#define PRINCIPALS_MAX 8U

struct principal_store {
    struct security_principal entries[PRINCIPALS_MAX];
    size_t count;
};

static bool identifier(const char *value)
{
    return value && *value &&
        strspn(value, "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-") == strlen(value);
}

static unsigned char nibble(char c)
{
    return (unsigned char)(c >= 'a' ? (c - 'a' + 10) : (c - '0'));
}

static bool decode(const char *text, unsigned char digest[32])
{
    if (!text || strspn(text, "0123456789abcdef") != 64) {
        return false;
    }
    for (size_t i = 0; i < 32; i++) {
        digest[i] = (unsigned char)((nibble(text[2 * i]) << 4) | nibble(text[2 * i + 1]));
    }
    return true;
}

static bool management_credential(const unsigned char *digest)
{
    const char *tokens[] = {getenv("MCPGUARD_ADMIN_TOKEN"), getenv("MCPGUARD_ADMIN_READ_TOKEN")};
    for (size_t i = 0; i < sizeof(tokens) / sizeof(tokens[0]); i++) {
        unsigned char data[SHA256_DIGEST_LENGTH];
        if (security_token_valid(tokens[i]) &&
            SHA256((const unsigned char *)tokens[i], strlen(tokens[i]), data) &&
            !CRYPTO_memcmp(digest, data, sizeof(data))) {
            return true;
        }
    }
    return false;
}

static bool parse_entry(struct principal_store *store, json_object *entry, const char *generation,
                        const struct route_config *routing)
{
    struct security_principal *principal = &store->entries[store->count];
    const char *id = mcp_string(entry, "principal_id", sizeof(principal->id) - 1);
    const char *tenant = mcp_string(entry, "tenant_id", sizeof(principal->tenant) - 1);
    json_object *credential = mcp_field(entry, "credential_generation", json_type_int);
    json_object *tools = mcp_field(entry, "allowed_tools", json_type_array);
    json_object *mrtr = mcp_field(entry, "mrtr", json_type_boolean);
    json_object *subscriptions = mcp_field(entry, "subscriptions", json_type_boolean);
    json_object *limit = NULL;
    bool has_limit = json_object_object_get_ex(entry, "max_outstanding", &limit);
    if (!identifier(id) || !identifier(tenant) || !credential || json_object_get_int64(credential) <= 0 ||
        !tools || !mrtr || !subscriptions || json_object_object_length(entry) != 7 + has_limit ||
        (has_limit && (!json_object_is_type(limit, json_type_int) || json_object_get_int64(limit) <= 0 ||
         json_object_get_int64(limit) > 192)) ||
        json_object_array_length(tools) > SECURITY_PRINCIPAL_TOOLS ||
        !decode(mcp_string(entry, "credential_sha256", 64), principal->actor) ||
        management_credential(principal->actor)) {
        return false;
    }
    for (size_t i = 0; i < store->count; i++) {
        if (!strcmp(store->entries[i].id, id) || !CRYPTO_memcmp(store->entries[i].actor, principal->actor, 32)) {
            return false;
        }
    }
    for (size_t i = 0; i < json_object_array_length(tools); i++) {
        json_object *name = json_object_array_get_idx(tools, i);
        if (!json_object_is_type(name, json_type_string)) {
            return false;
        }
        const char *tool = json_object_get_string(name);
        size_t length = (size_t)json_object_get_string_len(name);
        if (!length || length > MCP_NAME_MAX || strlen(tool) != length ||
            !route_config_known_tool(routing, tool) || security_principal_allows(principal, tool)) {
            return false;
        }
        memcpy(principal->tools[principal->tool_count++], tool, length + 1);
    }
    strcpy(principal->id, id);
    strcpy(principal->tenant, tenant);
    strcpy(principal->generation, generation);
    principal->credential_generation = (uint64_t)json_object_get_int64(credential);
    principal->mrtr = json_object_get_boolean(mrtr);
    principal->subscriptions = json_object_get_boolean(subscriptions);
    principal->max_outstanding = (unsigned)json_object_get_int64(limit);
    store->count++;
    return true;
}

static bool upstream_credential(const struct principal_store *store, const struct route_config *routing)
{
    for (size_t i = 0; i < MCP_UPSTREAMS_MAX; i++) {
        const char *name = routing->bindings[i].auth_env;
        const char *token = *name ? getenv(name) : NULL;
        unsigned char digest[SHA256_DIGEST_LENGTH];
        if (!security_token_valid(token) || !SHA256((const unsigned char *)token, strlen(token), digest)) {
            continue;
        }
        for (size_t j = 0; j < store->count; j++) {
            if (!CRYPTO_memcmp(digest, store->entries[j].actor, sizeof(digest))) {
                return true;
            }
        }
    }
    return false;
}

static bool tenant_limits(struct principal_store *store, json_object *limits)
{
    const size_t principal_count = store->count;
    if (principal_count > PRINCIPALS_MAX || !json_object_is_type(limits, json_type_object) ||
        (size_t)json_object_object_length(limits) > PRINCIPALS_MAX) {
        return false;
    }
    json_object_object_foreach(limits, tenant, limit) {
        int64_t count = json_object_get_int64(limit);
        if (!json_object_is_type(limit, json_type_int) || count <= 0 || count > 192) {
            return false;
        }
        bool found = false;
        for (size_t i = 0; i < principal_count; i++) {
            if (!strcmp(store->entries[i].tenant, tenant)) {
                store->entries[i].tenant_max_outstanding = (unsigned)count;
                found = true;
            }
        }
        if (!found) {
            return false;
        }
    }
    return true;
}

static struct principal_store *parse_store(json_object *root, const struct route_config *routing)
{
    const char *generation = mcp_string(root, "authorization_generation", 32);
    json_object *entries = mcp_field(root, "principals", json_type_array);
    size_t count = entries ? json_object_array_length(entries) : 0;
    json_object *limits = NULL;
    bool has_limits = json_object_object_get_ex(root, "tenant_limits", &limits);
    bool valid = identifier(generation) && count && count <= PRINCIPALS_MAX &&
        json_object_object_length(root) == 2 + has_limits;
    struct principal_store *store = valid ? calloc(1, sizeof(*store)) : NULL;
    for (size_t i = 0; store && i < count; i++) {
        if (!parse_entry(store, json_object_array_get_idx(entries, i), generation, routing)) {
            free(store);
            store = NULL;
        }
    }
    if (store && ((has_limits && !tenant_limits(store, limits)) || upstream_credential(store, routing))) {
        free(store);
        store = NULL;
    }
    return store;
}

struct principal_store *principal_store_load(const char *path, const struct route_config *routing)
{
    struct route_document document;
    if (!route_document_read(&document, path)) {
        return NULL;
    }
    json_object *root = mcp_parse(document.bytes, document.length);
    struct principal_store *store = parse_store(root, routing);
    json_object_put(root);
    return store;
}

struct principal_store *security_snapshot_principals(const struct route_config *routing,
                                                      const struct route_document *document)
{
    json_object *root = mcp_parse(document->bytes, document->length);
    struct principal_store *store = parse_store(mcp_field(root, "authorization", json_type_object), routing);
    json_object_put(root);
    return store;
}

const struct security_principal *principal_store_match(const struct principal_store *store, const char *authorization)
{
    unsigned char digest[SHA256_DIGEST_LENGTH];
    if (!authorization || strncmp(authorization, "Bearer ", 7) || !security_token_valid(authorization + 7) ||
        !SHA256((const unsigned char *)authorization + 7, strlen(authorization + 7), digest)) {
        return NULL;
    }
    const struct security_principal *match = NULL;
    for (size_t i = 0; i < store->count; i++) {
        if (!CRYPTO_memcmp(digest, store->entries[i].actor, sizeof(digest))) {
            match = &store->entries[i];
        }
    }
    return match;
}

bool security_principal_allows(const struct security_principal *principal, const char *tool)
{
    if (!principal) {
        return true;
    }
    for (size_t i = 0; i < principal->tool_count; i++) {
        if (!strcmp(principal->tools[i], tool)) {
            return true;
        }
    }
    return false;
}

bool security_principal_preserved(const struct principal_store *store, const struct security_principal *before)
{
    for (size_t i = 0; store && i < store->count; i++) {
        const struct security_principal *after = &store->entries[i];
        if (strcmp(after->id, before->id) || strcmp(after->tenant, before->tenant) ||
            after->credential_generation != before->credential_generation ||
            CRYPTO_memcmp(after->actor, before->actor, sizeof(before->actor)) || (before->mrtr && !after->mrtr)) {
            continue;
        }
        for (size_t j = 0; j < before->tool_count; j++) {
            if (!security_principal_allows(after, before->tools[j])) {
                return false;
            }
        }
        return true;
    }
    return false;
}

bool security_subscription_preserved(const struct principal_store *store, const unsigned char actor[32])
{
    for (size_t i = 0; store && i < store->count; i++) {
        const struct security_principal *entry = &store->entries[i];
        if (entry->subscriptions && !CRYPTO_memcmp(entry->actor, actor, sizeof(entry->actor))) {
            return true;
        }
    }
    return false;
}
