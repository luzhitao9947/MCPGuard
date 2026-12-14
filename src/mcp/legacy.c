#include "legacy.h"
#include "proxy.h"

#include <inttypes.h>
#include <openssl/rand.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>

#define SESSION_LIMIT 32
#define REPLAY_EVENTS 64
#define REPLAY_CONCURRENT 8
#define REPLAY_BYTES (128U * 1024U)

struct session {
    char id[LEGACY_SESSION_SIZE];
    uint64_t expires_ns;
    bool ready;
    uint64_t stream_id;
    struct evbuffer *replay;
    size_t ends[REPLAY_EVENTS];
    unsigned cached;
    bool completed;
};

struct legacy {
    struct session sessions[SESSION_LIMIT];
    uint64_t ttl_ns;
    uint64_t next_stream;
    unsigned active_replays;
};

struct legacy *legacy_new(unsigned ttl_seconds)
{
    struct legacy *adapter = calloc(1, sizeof(*adapter));
    if (adapter) {
        adapter->ttl_ns = (uint64_t)ttl_seconds * 1000000000;
    }
    return adapter;
}

static void clear_replay(struct session *session)
{
    if (session->replay) {
        evbuffer_free(session->replay);
        session->replay = NULL;
    }
    session->cached = 0;
    session->completed = false;
}

static void clear_session(struct session *session)
{
    clear_replay(session);
    *session = (struct session){0};
}

void legacy_free(struct legacy *adapter)
{
    if (adapter) {
        for (unsigned i = 0; i < SESSION_LIMIT; i++) {
            clear_session(&adapter->sessions[i]);
        }
        free(adapter);
    }
}

static struct session *find_session(struct legacy *adapter, const char *id, uint64_t now)
{
    if (!id || strlen(id) != LEGACY_SESSION_SIZE - 1) {
        return NULL;
    }
    for (unsigned i = 0; i < SESSION_LIMIT; i++) {
        struct session *s = &adapter->sessions[i];
        if (!strcmp(s->id, id)) {
            if (now >= s->expires_ns) {
                clear_session(s);
                return NULL;
            }
            return s;
        }
    }
    return NULL;
}

static struct session *new_session(struct legacy *adapter, uint64_t now)
{
    static const char digits[] = "0123456789abcdef";
    for (unsigned i = 0; i < SESSION_LIMIT; i++) {
        struct session *s = &adapter->sessions[i];
        if (!s->id[0] || now >= s->expires_ns) {
            unsigned char bytes[16];
            if (RAND_bytes(bytes, (int)sizeof(bytes)) != 1) {
                return NULL;
            }
            clear_session(s);
            for (size_t j = 0; j < sizeof(bytes); j++) {
                s->id[2 * j] = digits[bytes[j] >> 4];
                s->id[2 * j + 1] = digits[bytes[j] & 15];
            }
            s->expires_ns = now + adapter->ttl_ns;
            return s;
        }
    }
    return NULL;
}

static struct session *require_session(struct proxy *proxy, struct evhttp_request *http)
{
    struct evkeyvalq *headers = evhttp_request_get_input_headers(http);
    const char *id = evhttp_find_header(headers, "Mcp-Session-Id");
    const char *version = evhttp_find_header(headers, "MCP-Protocol-Version");
    if (!id || (version && strcmp(version, LEGACY_VERSION))) {
        evhttp_send_reply(http, 400, NULL, NULL);
        return NULL;
    }
    struct session *s = find_session(proxy->legacy, id, trace_now().mono_ns);
    if (!s) {
        evhttp_send_reply(http, 404, NULL, NULL);
        return NULL;
    }
    return s;
}

static json_object *valid_id(json_object *root, const char *key)
{
    json_object *id = mcp_field(root, key, json_type_int);
    return id ? id : mcp_string(root, key, 256) ? mcp_field(root, key, json_type_string) : NULL;
}

static void reply_error(struct evhttp_request *http, int status, json_object *id, int code,
                        const char *message, int64_t *rpc_error)
{
    *rpc_error = code;
    send_json(http, status, mcp_error(id, code, message, NULL));
}

static void initialize(struct proxy *proxy, struct evhttp_request *http, json_object *id, json_object *params,
                       int64_t *rpc_error)
{
    struct evkeyvalq *headers = evhttp_request_get_input_headers(http);
    json_object *client = mcp_field(params, "clientInfo", json_type_object);
    const char *offered = mcp_string(params, "protocolVersion", 32);
    if (!id || !offered || !*offered || !mcp_field(params, "capabilities", json_type_object) ||
        !mcp_string(client, "name", 128) || !mcp_string(client, "version", 64) ||
        evhttp_find_header(headers, "Mcp-Session-Id")) {
        reply_error(http, 400, id, -32602, "Invalid legacy initialize", rpc_error);
        return;
    }
    const char *version = evhttp_find_header(headers, "MCP-Protocol-Version");
    if (version && strcmp(version, LEGACY_VERSION)) {
        reply_error(http, 400, id, -32602, "Unsupported legacy protocol header", rpc_error);
        return;
    }
    struct session *s = new_session(proxy->legacy, trace_now().mono_ns);
    if (!s) {
        reply_error(http, 503, id, -32603, "Legacy session unavailable", rpc_error);
        return;
    }
    if (evhttp_add_header(evhttp_request_get_output_headers(http), "Mcp-Session-Id", s->id) != 0) {
        clear_session(s);
        evhttp_send_reply(http, 500, NULL, NULL);
        return;
    }
    json_object *reply = mcp_discover(id);
    json_object *result = mcp_field(reply, "result", json_type_object);
    json_object *meta = mcp_field(result, "_meta", json_type_object);
    json_object *server = mcp_field(meta, MCP_META_SERVER, json_type_object);
    json_object_object_add(result, "serverInfo", json_object_get(server));
    json_object_object_del(result, "supportedVersions");
    json_object_object_del(result, "_meta");
    json_object_object_add(result, "protocolVersion", json_object_new_string(LEGACY_VERSION));
    send_json(http, 200, reply);
}

bool legacy_post(struct proxy *proxy, struct evhttp_request *http, json_object *root,
                 struct mcp_headers *normalized, const char **session_id, int64_t *rpc_error)
{
    const char *version = mcp_string(root, "jsonrpc", 3);
    const char *method = mcp_string(root, "method", 64);
    json_object *id = valid_id(root, "id");
    json_object *params = mcp_field(root, "params", json_type_object);
    json_object *value = NULL;
    if (!version || strcmp(version, "2.0") || !method ||
        json_object_object_get_ex(root, "result", &value) ||
        json_object_object_get_ex(root, "error", &value) ||
        (json_object_object_get_ex(root, "params", &value) && !params) ||
        (json_object_object_get_ex(root, "id", &value) && !id)) {
        reply_error(http, 400, id, -32600, "Invalid legacy request", rpc_error);
        return false;
    }
    if (!strcmp(method, "initialize")) {
        initialize(proxy, http, id, params, rpc_error);
        return false;
    }
    struct session *s = require_session(proxy, http);
    if (!s) {
        return false;
    }
    if (!id && !strcmp(method, "notifications/initialized")) {
        s->ready = true;
        s->expires_ns = trace_now().mono_ns + proxy->legacy->ttl_ns;
        evhttp_send_reply(http, 202, NULL, NULL);
        return false;
    }
    if (!s->ready) {
        reply_error(http, 400, id, -32600, "Legacy session is not initialized", rpc_error);
        return false;
    }
    if (!id && !strcmp(method, "notifications/cancelled")) {
        json_object *cancel = valid_id(params, "requestId");
        if (!cancel) {
            evhttp_send_reply(http, 400, NULL, NULL);
        } else {
            proxy_cancel_legacy(proxy, s->id, cancel);
            evhttp_send_reply(http, 202, NULL, NULL);
        }
        return false;
    }
    if (!id) {
        evhttp_send_reply(http, 400, NULL, NULL);
        return false;
    }
    if (strcmp(method, "tools/list") && strcmp(method, "tools/call") && strcmp(method, "ping")) {
        reply_error(http, 200, id, -32601, "Unsupported legacy method", rpc_error);
        return false;
    }
    if (proxy_legacy_active(proxy, s->id, id)) {
        reply_error(http, 400, id, -32600, "Request ID already active in session", rpc_error);
        return false;
    }
    if (!params) {
        params = json_object_new_object();
        json_object_object_add(root, "params", params);
    }
    if (json_object_object_get_ex(params, "task", &value)) {
        reply_error(http, 200, id, -32602, "Task augmentation is unavailable", rpc_error);
        return false;
    }
    json_object *meta = mcp_field(params, "_meta", json_type_object);
    if (!meta) {
        if (json_object_object_get_ex(params, "_meta", &value)) {
            reply_error(http, 200, id, -32602, "Invalid legacy metadata", rpc_error);
            return false;
        }
        meta = json_object_new_object();
        json_object_object_add(params, "_meta", meta);
    }
    json_object_object_del(meta, MCP_META_CLIENT);
    json_object_object_add(meta, MCP_META_VERSION, json_object_new_string(MCP_VERSION));
    json_object_object_add(meta, MCP_META_CAPS, json_object_new_object());
    s->expires_ns = trace_now().mono_ns + proxy->legacy->ttl_ns;
    *session_id = evhttp_find_header(evhttp_request_get_input_headers(http), "Mcp-Session-Id");
    *normalized = (struct mcp_headers){
        .version = MCP_VERSION, .method = method, .name = mcp_string(params, "name", MCP_NAME_MAX)
    };
    return true;
}

static bool accepts_sse(const char *value)
{
    if (!value) {
        return false;
    }
    const char type[] = "text/event-stream";
    do {
        value += strspn(value, " \t");
        size_t length = strcspn(value, ";, \t");
        if (length == sizeof(type) - 1 && !strncasecmp(value, type, length)) {
            return true;
        }
        value = strchr(value, ',');
    } while (value && *++value);
    return false;
}

static void event_id(char text[40], uint64_t stream, unsigned event)
{
    snprintf(text, 40, "%016" PRIx64 "-%u", stream, event);
}

static void replay_closed(struct evhttp_connection *connection, void *context)
{
    (void)connection;
    struct legacy *adapter = context;
    adapter->active_replays--;
}

static void replay_completed(struct evhttp_request *http, void *context)
{
    struct evhttp_connection *connection = evhttp_request_get_connection(http);
    evhttp_connection_set_closecb(connection, NULL, NULL);
    replay_closed(connection, context);
}

static void replay_after(struct legacy *adapter, struct evhttp_request *http, struct session *s,
                         const char *last)
{
    if (!s->completed || !s->replay) {
        evhttp_send_reply(http, 410, NULL, NULL);
        return;
    }
    for (unsigned i = 0; i < s->cached; i++) {
        char expected[40];
        event_id(expected, s->stream_id, i + 1);
        if (!strcmp(last, expected)) {
            if (i + 1 == s->cached) {
                evhttp_add_header(evhttp_request_get_output_headers(http), "Content-Type", "text/event-stream");
                evhttp_send_reply(http, 200, NULL, NULL);
                return;
            }
            if (adapter->active_replays >= REPLAY_CONCURRENT) {
                evhttp_send_reply(http, 503, NULL, NULL);
                return;
            }
            struct evbuffer *body = evbuffer_new();
            const unsigned char *bytes = evbuffer_pullup(s->replay, -1);
            size_t offset = s->ends[i];
            if (!body || !bytes || evbuffer_add(body, bytes + offset,
                        evbuffer_get_length(s->replay) - offset) != 0) {
                if (body) {
                    evbuffer_free(body);
                }
                evhttp_send_reply(http, 503, NULL, NULL);
                return;
            }
            evhttp_add_header(evhttp_request_get_output_headers(http), "Content-Type", "text/event-stream");
            evhttp_add_header(evhttp_request_get_output_headers(http), "Cache-Control", "no-cache");
            adapter->active_replays++;
            evhttp_connection_set_closecb(evhttp_request_get_connection(http), replay_closed, adapter);
            evhttp_request_set_on_complete_cb(http, replay_completed, adapter);
            evhttp_send_reply(http, 200, NULL, body);
            evbuffer_free(body);
            return;
        }
    }
    evhttp_send_reply(http, 410, NULL, NULL);
}

void legacy_http(struct proxy *proxy, struct evhttp_request *http)
{
    struct session *s = require_session(proxy, http);
    if (!s) {
        return;
    }
    if (evhttp_request_get_command(http) == EVHTTP_REQ_DELETE) {
        proxy_cancel_legacy(proxy, s->id, NULL);
        clear_session(s);
        evhttp_send_reply(http, 204, NULL, NULL);
        return;
    }
    struct evkeyvalq *headers = evhttp_request_get_input_headers(http);
    const char *last = evhttp_find_header(headers, "Last-Event-ID");
    if (!s->ready) {
        evhttp_send_reply(http, 400, NULL, NULL);
    } else if (!accepts_sse(evhttp_find_header(headers, "Accept"))) {
        evhttp_send_reply(http, 406, NULL, NULL);
    } else if (!last || !*last) {
        evhttp_add_header(evhttp_request_get_output_headers(http), "Allow", "POST, DELETE");
        evhttp_send_reply(http, 405, NULL, NULL);
    } else {
        replay_after(proxy->legacy, http, s, last);
    }
}

void legacy_shape_response(struct evhttp_request *http, json_object *message)
{
    if (strcmp(evhttp_request_get_uri(http), LEGACY_PATH)) {
        return;
    }
    json_object *result = mcp_field(message, "result", json_type_object);
    if (result) {
        json_object_object_del(result, "resultType");
        json_object_object_del(result, "ttlMs");
        json_object_object_del(result, "cacheScope");
        json_object *meta = mcp_field(result, "_meta", json_type_object);
        if (meta) {
            json_object_object_del(meta, MCP_META_SERVER);
        }
    }
}

void legacy_tag_event(struct legacy *adapter, const char *session_id, struct legacy_stream *stream,
                      struct evbuffer *event)
{
    struct session *s = find_session(adapter, session_id, trace_now().mono_ns);
    if (!stream->id) {
        stream->id = ++adapter->next_stream;
        if (s) {
            clear_replay(s);
            s->stream_id = stream->id;
            s->replay = evbuffer_new();
        }
    }
    char id[40];
    event_id(id, stream->id, ++stream->events);
    char prefix[48];
    int length = snprintf(prefix, sizeof(prefix), "id: %s\n", id);
    bool tagged = length > 0 && (size_t)length < sizeof(prefix) &&
                  evbuffer_prepend(event, prefix, (size_t)length) == 0;
    if (!s || s->stream_id != stream->id || !s->replay) {
        return;
    }
    size_t bytes = evbuffer_get_length(event);
    if (!tagged || s->cached >= REPLAY_EVENTS ||
        bytes > REPLAY_BYTES - evbuffer_get_length(s->replay)) {
        clear_replay(s);
        return;
    }
    const unsigned char *data = evbuffer_pullup(event, -1);
    if (!data || evbuffer_add(s->replay, data, bytes) != 0) {
        clear_replay(s);
        return;
    }
    s->ends[s->cached++] = evbuffer_get_length(s->replay);
}

void legacy_complete_stream(struct legacy *adapter, const char *session_id, struct legacy_stream stream)
{
    struct session *s = find_session(adapter, session_id, trace_now().mono_ns);
    if (s && s->stream_id == stream.id && s->replay && s->cached == stream.events) {
        s->completed = true;
    }
}
