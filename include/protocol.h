#ifndef MCPGUARD_PROTOCOL_H
#define MCPGUARD_PROTOCOL_H

#include <stdbool.h>
#include <stddef.h>
#include <json-c/json.h>

#define MCP_VERSION "2026-07-28"
#define MCP_META_VERSION "io.modelcontextprotocol/protocolVersion"
#define MCP_META_CAPS "io.modelcontextprotocol/clientCapabilities"
#define MCP_META_CLIENT "io.modelcontextprotocol/clientInfo"
#define MCP_META_SERVER "io.modelcontextprotocol/serverInfo"
#define MCP_REQUEST_MAX (64U * 1024U)
#define MCP_RESPONSE_MAX (256U * 1024U)
#define MCP_NAME_MAX 128U

struct mcp_request {
    json_object *id;
    json_object *params;
    const char *method;
    const char *name;
};

struct mcp_headers {
    const char *version;
    const char *method;
    const char *name;
    bool allow_state_continuation;
    bool allow_input_responses;
};

json_object *mcp_parse(const void *data, size_t length);
json_object *mcp_field(json_object *object, const char *key, enum json_type type);
const char *mcp_string(json_object *object, const char *key, size_t limit);
int mcp_validate(json_object *root, struct mcp_headers headers, struct mcp_request *request);
json_object *mcp_error(json_object *id, int code, const char *message, json_object *data);
json_object *mcp_versions(void);
json_object *mcp_discover(json_object *id);
bool mcp_response_valid(json_object *root, json_object *id);
bool mcp_json_media(const char *value);
bool mcp_accepts_transport(const char *value);

#endif
