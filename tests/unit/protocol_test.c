#include "protocol.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define CHECK(condition) do { \
    if (!(condition)) { \
        fprintf(stderr, "%s:%d: %s\n", __FILE__, __LINE__, #condition); \
        return EXIT_FAILURE; \
    } \
} while (0)

#define CALL(name) "{\"jsonrpc\":\"2.0\",\"id\":42,\"method\":\"tools/call\"," \
    "\"params\":{\"name\":\"" name "\",\"_meta\":{\"" MCP_META_VERSION "\":\"" MCP_VERSION \
    "\",\"" MCP_META_CAPS "\":{}}}}"

int main(void)
{
    const char bad[] = "{\"x\":1}{}";
    const char utf8[] = "{\"x\":\"\xff\"}";
    CHECK(!mcp_parse(bad, strlen(bad)));
    CHECK(!mcp_parse(utf8, strlen(utf8)));
    CHECK(!mcp_parse("{", 1));

    const char body[] = CALL("\u95f8");
    json_object *root = mcp_parse(body, strlen(body));
    CHECK(root);
    struct mcp_request request;
    struct mcp_headers headers = {.version = MCP_VERSION, .method = "tools/call", .name = "=?base64?6Ze4?="};
    CHECK(mcp_validate(root, headers, &request) == 0);
    CHECK(json_object_get_int(request.id) == 42);
    headers.name = "=?base64?6Ze4=?=";
    CHECK(mcp_validate(root, headers, &request) == -32020);
    headers.name = NULL;
    CHECK(mcp_validate(root, headers, &request) == -32020);
    json_object *result = mcp_discover(request.id);
    CHECK(mcp_response_valid(result, request.id));
    json_object *wrong_id = json_object_new_string("42");
    CHECK(!mcp_response_valid(result, wrong_id));
    json_object_put(wrong_id);
    json_object_put(result);
    json_object_put(root);

    const char nul[] = CALL("foo\\u0000bar");
    root = mcp_parse(nul, strlen(nul));
    CHECK(root);
    CHECK(mcp_validate(root, headers, &request) == -32602);
    json_object_put(root);
    CHECK(mcp_accepts_transport("text/event-stream , application/json"));
    CHECK(!mcp_accepts_transport("application/json, text/event-streamx"));
    CHECK(mcp_json_media("Application/JSON;charset=utf-8"));
    CHECK(!mcp_json_media("application/json-other"));
    return EXIT_SUCCESS;
}
