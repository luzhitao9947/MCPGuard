#include "protocol.h"
#include "mrtr.h"

#include <limits.h>
#include <math.h>
#include <string.h>
#include <strings.h>
#include <openssl/evp.h>

#define MCP_JSON_NODES_MAX 65536U

static bool count_owned_members(json_object *value, size_t *remaining, size_t *nodes)
{
    if (!*nodes || (json_object_is_type(value, json_type_double) && !isfinite(json_object_get_double(value)))) {
        return false;
    }
    --*nodes;
    if (json_object_is_type(value, json_type_object)) {
        size_t members = (size_t)json_object_object_length(value);
        if (members > *remaining) {
            return false;
        }
        *remaining -= members;
        json_object_object_foreach(value, name, child) {
            (void)name;
            if (!count_owned_members(child, remaining, nodes)) {
                return false;
            }
        }
    } else if (json_object_is_type(value, json_type_array)) {
        for (size_t i = 0; i < json_object_array_length(value); i++) {
            if (!count_owned_members(json_object_array_get_idx(value, i), remaining, nodes)) {
                return false;
            }
        }
    }
    return true;
}

static bool digit(unsigned char byte)
{
    return byte >= '0' && byte <= '9';
}

static bool integer_literal_fits(const unsigned char *wire, size_t length, size_t start, size_t *end)
{
    bool negative = wire[start] == '-';
    size_t first = start + negative;
    *end = first;
    while (*end < length && digit(wire[*end])) {
        (*end)++;
    }
    if (*end < length && (wire[*end] == '.' || wire[*end] == 'e' || wire[*end] == 'E')) {
        /* The tokenizer has already checked syntax. The parsed double gets a finite-value check. */
        while (*end < length && (digit(wire[*end]) || wire[*end] == '.' || wire[*end] == 'e' ||
               wire[*end] == 'E' || wire[*end] == '+' || wire[*end] == '-')) {
            (*end)++;
        }
        return true;
    }
    uint64_t limit = negative ? (uint64_t)INT64_MAX + 1 : UINT64_MAX;
    uint64_t number = 0;
    for (size_t i = first; i < *end; i++) {
        unsigned value = (unsigned)(wire[i] - '0');
        if (number > (limit - value) / 10) {
            return false;
        }
        number = number * 10 + value;
    }
    return true;
}

/* Run after strict JSON validation. Each colon outside a string denotes one object member. */
static bool unambiguous_members(const unsigned char *wire, size_t length, json_object *root)
{
    size_t members = 0;
    bool quoted = false, nul = false;
    for (size_t i = 0; i < length; i++) {
        unsigned char byte = wire[i];
        if (!quoted) {
            if (byte == ':') {
                members++;
            } else if (byte == '"') {
                nul = false;
                quoted = true;
            } else if (byte == '-' || digit(byte)) {
                size_t end;
                if (!integer_literal_fits(wire, length, i, &end)) {
                    return false;
                }
                i = end - 1;
            }
        } else if (byte == '\\' && i + 1 < length) {
            ++i;
            if (length - i >= 5 && !memcmp(wire + i, "u0000", 5)) {
                nul = true;
            }
        } else if (byte == '"') {
            quoted = false;
            if (nul) {
                size_t next = i + 1;
                while (next < length && (wire[next] == ' ' || wire[next] == '\r' || wire[next] == '\n' || wire[next] == '\t')) {
                    next++;
                }
                if (next < length && wire[next] == ':') {
                    return false;
                }
            }
        }
    }
    size_t nodes = MCP_JSON_NODES_MAX;
    return count_owned_members(root, &members, &nodes) && !members;
}

json_object *mcp_parse(const void *data, size_t length)
{
    if (!data || length == 0 || length > INT_MAX) {
        return NULL;
    }
    struct json_tokener *parser = json_tokener_new_ex(32);
    if (!parser) {
        return NULL;
    }
    json_tokener_set_flags(parser, JSON_TOKENER_STRICT | JSON_TOKENER_VALIDATE_UTF8);
    json_object *root = json_tokener_parse_ex(parser, data, (int)length);
    if (json_tokener_get_error(parser) != json_tokener_success ||
        json_tokener_get_parse_end(parser) != length || !unambiguous_members(data, length, root)) {
        json_object_put(root);
        root = NULL;
    }
    json_tokener_free(parser);
    return root;
}

json_object *mcp_field(json_object *object, const char *key, enum json_type type)
{
    json_object *field = NULL;
    if (!json_object_is_type(object, json_type_object) ||
        !json_object_object_get_ex(object, key, &field) || !json_object_is_type(field, type)) {
        return NULL;
    }
    return field;
}

const char *mcp_string(json_object *object, const char *key, size_t limit)
{
    json_object *field = mcp_field(object, key, json_type_string);
    if (!field) {
        return NULL;
    }
    size_t length = (size_t)json_object_get_string_len(field);
    const char *value = json_object_get_string(field);
    return length <= limit && strlen(value) == length ? value : NULL;
}

static bool matches_name(const char *header, const char *name)
{
    if (!header) {
        return false;
    }
    const char prefix[] = "=?base64?";
    size_t length = strlen(header);
    if (length >= 11 && strncmp(header, prefix, sizeof(prefix) - 1) == 0 &&
        strcmp(header + length - 2, "?=") == 0) {
        unsigned char encoded[4 * ((MCP_NAME_MAX + 2) / 3) + 1];
        int encoded_size = EVP_EncodeBlock(encoded, (const unsigned char *)name, (int)strlen(name));
        size_t payload_length = length - 11;
        return (size_t)encoded_size == payload_length &&
               memcmp(header + sizeof(prefix) - 1, encoded, payload_length) == 0;
    }
    for (const unsigned char *cursor = (const unsigned char *)header; *cursor; cursor++) {
        if ((*cursor < 0x20 && *cursor != '\t') || *cursor > 0x7e) {
            return false;
        }
    }
    return strcmp(header, name) == 0;
}

int mcp_validate(json_object *root, struct mcp_headers headers, struct mcp_request *request)
{
    *request = (struct mcp_request){0};
    const char *rpc = mcp_string(root, "jsonrpc", 3);
    request->method = mcp_string(root, "method", 64);
    json_object *value = NULL;
    bool has_id = json_object_is_type(root, json_type_object) &&
                  json_object_object_get_ex(root, "id", &value);
    if (has_id && (json_object_is_type(value, json_type_int) ||
                   mcp_string(root, "id", 256))) {
        request->id = value;
    }
    if (!rpc || strcmp(rpc, "2.0") || !request->method || !*request->method ||
        (has_id && !request->id) || json_object_object_get_ex(root, "result", &value) ||
        json_object_object_get_ex(root, "error", &value)) {
        return -32600;
    }
    if (!has_id) {
        if (json_object_object_get_ex(root, "params", &value) &&
            !json_object_is_type(value, json_type_object)) {
            return -32600;
        }
        return -32601;
    }

    request->params = mcp_field(root, "params", json_type_object);
    json_object *meta = mcp_field(request->params, "_meta", json_type_object);
    const char *version = mcp_string(meta, MCP_META_VERSION, 32);
    if (strcmp(request->method, "initialize") == 0 && (!version || !headers.version)) {
        return -32022;
    }
    if (!version || !mcp_field(meta, MCP_META_CAPS, json_type_object)) {
        return -32602;
    }
    if (json_object_object_get_ex(meta, MCP_META_CLIENT, &value) &&
        (!mcp_string(value, "name", 256) || !mcp_string(value, "version", 64))) {
        return -32602;
    }
    if (!headers.version || !headers.method || strcmp(version, headers.version) ||
        strcmp(request->method, headers.method)) {
        return -32020;
    }
    if (strcmp(version, MCP_VERSION)) {
        return -32022;
    }

    bool call = strcmp(request->method, "tools/call") == 0;
    bool prompt = strcmp(request->method, "prompts/get") == 0;
    bool read = strcmp(request->method, "resources/read") == 0;
    if (call || prompt || read) {
        request->name = mcp_string(request->params, read ? "uri" : "name", MCP_NAME_MAX);
        if (!request->name || !*request->name) {
            return -32602;
        }
        if (!matches_name(headers.name, request->name)) {
            return -32020;
        }
    }
    if (call) {
        if (json_object_object_get_ex(request->params, "arguments", &value) &&
            !json_object_is_type(value, json_type_object)) {
            return -32602;
        }
        bool state_present = json_object_object_get_ex(request->params, "requestState", &value);
        if ((state_present &&
             (!headers.allow_state_continuation || !mcp_string(request->params, "requestState", MCP_MRTR_HANDLE_BYTES - 1))) ||
            (json_object_object_get_ex(request->params, "inputResponses", &value) &&
             (!state_present || !headers.allow_input_responses || !json_object_is_type(value, json_type_object)))) {
            return -32602;
        }
    }
    return 0;
}

static json_object *envelope(json_object *id)
{
    json_object *root = json_object_new_object();
    json_object_object_add(root, "jsonrpc", json_object_new_string("2.0"));
    if (id) {
        json_object_object_add(root, "id", json_object_get(id));
    }
    return root;
}

json_object *mcp_error(json_object *id, int code, const char *message, json_object *data)
{
    json_object *root = envelope(id);
    json_object *error = json_object_new_object();
    json_object_object_add(root, "error", error);
    json_object_object_add(error, "code", json_object_new_int(code));
    json_object_object_add(error, "message", json_object_new_string(message));
    if (data) {
        json_object_object_add(error, "data", data);
    }
    return root;
}

json_object *mcp_versions(void)
{
    json_object *versions = json_object_new_array();
    json_object_array_add(versions, json_object_new_string(MCP_VERSION));
    return versions;
}

json_object *mcp_discover(json_object *id)
{
    json_object *root = envelope(id);
    json_object *result = json_object_new_object();
    json_object *caps = json_object_new_object();
    json_object *meta = json_object_new_object();
    json_object *server = json_object_new_object();
    json_object_object_add(root, "result", result);
    json_object_object_add(result, "resultType", json_object_new_string("complete"));
    json_object_object_add(result, "supportedVersions", mcp_versions());
    json_object_object_add(result, "capabilities", caps);
    json_object_object_add(caps, "tools", json_object_new_object());
    json_object_object_add(result, "_meta", meta);
    json_object_object_add(meta, MCP_META_SERVER, server);
    json_object_object_add(server, "name", json_object_new_string("MCPGuard"));
    json_object_object_add(server, "version", json_object_new_string("0.1.0"));
    return root;
}

bool mcp_response_valid(json_object *root, json_object *id)
{
    const char *rpc = mcp_string(root, "jsonrpc", 3);
    json_object *response_id = NULL;
    json_object *result = NULL;
    json_object *error = NULL;
    if (!rpc || strcmp(rpc, "2.0") ||
        !json_object_object_get_ex(root, "id", &response_id) ||
        !json_object_equal(id, response_id)) {
        return false;
    }
    bool has_result = json_object_object_get_ex(root, "result", &result);
    bool has_error = json_object_object_get_ex(root, "error", &error);
    if (has_result == has_error) {
        return false;
    }
    if (has_error) {
        return mcp_field(error, "code", json_type_int) && mcp_string(error, "message", 2048);
    }
    const char *kind = mcp_string(result, "resultType", 32);
    return kind && strcmp(kind, "complete") == 0;
}

bool mcp_json_media(const char *value)
{
    static const char type[] = "application/json";
    return value && strncasecmp(value, type, sizeof(type) - 1) == 0 &&
           (value[sizeof(type) - 1] == '\0' || value[sizeof(type) - 1] == ';');
}

bool mcp_accepts_transport(const char *value)
{
    bool json = false;
    bool sse = false;
    while (value && *value) {
        value += strspn(value, " \t");
        size_t length = strcspn(value, ",");
        size_t type_length = strcspn(value, ",; \t");
        json |= type_length == 16 && strncasecmp(value, "application/json", 16) == 0;
        sse |= type_length == 17 && strncasecmp(value, "text/event-stream", 17) == 0;
        value += length;
        if (*value == ',') {
            value++;
        }
    }
    return json && sse;
}
