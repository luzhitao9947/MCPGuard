#ifndef MCPGUARD_LEGACY_H
#define MCPGUARD_LEGACY_H

#include "protocol.h"
#include <event2/http.h>
#include <event2/buffer.h>
#include <stdint.h>

#define LEGACY_PATH "/mcp/legacy"
#define LEGACY_VERSION "2025-11-25"
#define LEGACY_SESSION_SIZE 33U

struct proxy;
struct legacy;
struct legacy_stream {
    uint64_t id;
    unsigned events;
};

struct legacy *legacy_new(unsigned ttl_seconds);
void legacy_free(struct legacy *adapter);
void legacy_http(struct proxy *proxy, struct evhttp_request *http);
bool legacy_post(struct proxy *proxy, struct evhttp_request *http, json_object *root,
                 struct mcp_headers *normalized, const char **session_id, int64_t *rpc_error);
void legacy_shape_response(struct evhttp_request *http, json_object *message);
void legacy_tag_event(struct legacy *adapter, const char *session_id, struct legacy_stream *stream,
                      struct evbuffer *event);
void legacy_complete_stream(struct legacy *adapter, const char *session_id, struct legacy_stream stream);

#endif
