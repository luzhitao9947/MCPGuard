#ifndef MCPGUARD_PARAM_HEADERS_H
#define MCPGUARD_PARAM_HEADERS_H

#include <stdbool.h>
#include <stddef.h>
#include <json-c/json.h>

#define MCP_PARAM_PREFIX "Mcp-Param-"
#define MCP_PARAM_NAME_MAX 32
#define MCP_PARAM_VALUE_MAX 256
#define MCP_PARAM_ENCODED_SIZE (4 * ((MCP_PARAM_VALUE_MAX + 2) / 3) + sizeof("=?base64?" "?="))

struct evkeyvalq;

struct mcp_param_header {
    char name[sizeof(MCP_PARAM_PREFIX) + MCP_PARAM_NAME_MAX];
    char value[MCP_PARAM_ENCODED_SIZE];
    bool present;
};

struct mcp_param_headers {
    struct mcp_param_header entries[8];
    size_t count;
};

bool mcp_param_collect(json_object *schema, json_object *arguments, struct mcp_param_headers *headers);
bool mcp_param_match(const struct mcp_param_headers *headers, const struct evkeyvalq *wire);

#endif
