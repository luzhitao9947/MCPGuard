#include "live_calls.h"
#include "proxy.h"

#include <event2/buffer.h>
#include <stdlib.h>
#include <string.h>

/* Only the reactor touches these objects. The ring retains terminal records, not
 * evhttp requests, credentials, RPC messages or references into route snapshots. */
enum { CAPACITY = 128, PAGE = 16, ROW_LIMIT = 3900, UPSTREAM_LIMIT = 4, NAME_LIMIT = 8 };
struct live_calls {
    json_object *rows[CAPACITY];
    uint64_t latest, dropped;
};

struct live_call {
    struct live_calls *owner;
    json_object *row, *upstreams;
    const char *method;  /* Static protocol name. */
    unsigned omitted;
    bool allowed, denied, invalid_token, result, tool_error, continued;
};

struct live_calls *live_calls_open(void)
{
    return calloc(1, sizeof(struct live_calls));
}

void live_calls_close(struct live_calls *calls)
{
    if (calls) {
        for (size_t i = 0; i < CAPACITY; i++) {
            json_object_put(calls->rows[i]);
        }
        free(calls);
    }
}

static void text(json_object *obj, const char *key, const char *value)
{
    json_object_object_add(obj, key, value && *value ? json_object_new_string(value) : NULL);
}

void live_begin(struct live_calls *calls, struct trace *trace, bool legacy)
{
    struct live_call *c = calloc(1, sizeof(*c));
    if (!c || !(c->row = json_object_new_object()) || !(c->upstreams = json_object_new_array_ext(UPSTREAM_LIMIT))) {
        if (c) {
            json_object_put(c->row);
            free(c);
        }
        calls->dropped++;
        return;
    }
    c->owner = calls;
    trace->live = c;
    text(c->row, "protocol", legacy ? "legacy" : "modern");
    json_object_object_add(c->row, "request_id", NULL);
    json_object_object_add(c->row, "reason", NULL);
    json_object_object_add(c->row, "summary", NULL);
}

void live_identify(const struct trace *trace, json_object *root, const char *authorization)
{
    struct live_call *c = trace->live;
    if (!c) {
        return;
    }
    static const char *const methods[] = {
        "server/discover", "ping", "tools/list", "tools/call", "initialize",
        "notifications/initialized", "notifications/cancelled", "subscriptions/listen"
    };
    const char *method = mcp_string(root, "method", 64);
    for (size_t i = 0; method && i < sizeof(methods) / sizeof(*methods); i++) {
        if (!strcmp(method, methods[i])) {
            c->method = methods[i];
            break;
        }
    }
    /* Keep integer IDs lossless even for JS readers. Omit arbitrary free text. */
    json_object *number = mcp_field(root, "id", json_type_int);
    const char *id = number ? json_object_get_string(number) : mcp_string(root, "id", 128);
    if (id && *id && strspn(id, "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_.:-") == strlen(id) &&
        (!authorization || strlen(authorization) < 7 || strcmp(id, authorization + 7))) {
        text(c->row, "request_id", id);
        text(c->row, "id_type", number ? "number" : "string");
    }
}

void live_policy(const struct trace *trace, const char *reason)
{
    struct live_call *c = trace->live;
    if (!c || c->denied) {
        return;
    }
    c->allowed = !reason;
    c->denied = reason != NULL;
    if (reason) {
        text(c->row, "reason", reason);
        text(c->row, "decision_tool", trace->tool);
    }
}

void live_invalid_token(const struct trace *trace)
{
    if (trace->live) {
        trace->live->invalid_token = true;
        live_policy(trace, "invalid_token");
    }
}

void live_upstream(const struct trace *trace, const char *server, int status, const char *result, bool submitted)
{
    struct live_call *c = trace->live;
    if (!c) {
        return;
    }
    json_object *item = NULL;
    if (json_object_array_length(c->upstreams) >= UPSTREAM_LIMIT || !(item = json_object_new_object())) {
        c->omitted++;
        return;
    }
    text(item, "name", server);
    text(item, "method", trace->method);
    text(item, "span_id", trace->span_id);
    text(item, "result", result);
    json_object_object_add(item, "submitted", json_object_new_boolean(submitted));
    json_object_object_add(item, "http_status", status ? json_object_new_int(status) : NULL);
    uint64_t now = trace_now().mono_ns;
    json_object_object_add(item, "duration_us", json_object_new_uint64(now >= trace->start.mono_ns ?
                           (now - trace->start.mono_ns) / 1000 : 0));
    if (json_object_array_add(c->upstreams, item) != 0) {
        json_object_put(item);
        c->omitted++;
    }
}

/* Expose only bounded, typed fields from the two registered diagnostic tools.
 * Never mirror arbitrary tool text, arguments, _meta, client-supplied labels or errors. */
static json_object *summary(const struct trace *trace, json_object *result)
{
    json_object *obj = json_object_new_object();
    if (!obj) {
        return NULL;
    }
    json_object *tools = mcp_field(result, "tools", json_type_array);
    json_object *data = mcp_field(result, "structuredContent", json_type_object);
    if (tools && trace->method && !strcmp(trace->method, "tools/list")) {
        size_t n = json_object_array_length(tools);
        json_object *names = json_object_new_array_ext(NAME_LIMIT);
        for (size_t i = 0; names && i < n && i < NAME_LIMIT; i++) {
            const char *name = mcp_string(json_object_array_get_idx(tools, i), "name", MCP_NAME_MAX);
            if (name) {
                json_object_array_add(names, json_object_new_string(name));
            }
        }
        json_object_object_add(obj, "names", names);
        json_object_object_add(obj, "tool_count", json_object_new_uint64(n));
    } else if (data && trace->tool && !strcmp(trace->tool, "metrics__sample")) {
        static const char *const keys[] = {"mcpguard_proxy_active_requests", "mcpguard_proxy_queued_requests",
                                           "mcpguard_upstream_requests", "mcpguard_reactor_timer_lag_peak_us"};
        json_object *values = mcp_field(data, "metrics", json_type_object);
        json_object *metrics = json_object_new_object();
        for (size_t i = 0; metrics && i < sizeof(keys) / sizeof(*keys); i++) {
            json_object *v = mcp_field(values, keys[i], json_type_int);
            if (v && json_object_get_int64(v) >= 0) {
                json_object_object_add(metrics, keys[i], json_object_new_uint64(json_object_get_uint64(v)));
            }
        }
        if (!metrics || !json_object_object_length(metrics)) {
            json_object_put(metrics);
            json_object_put(obj);
            return NULL;
        }
        json_object_object_add(obj, "metrics", metrics);
    } else if (data && trace->tool && !strcmp(trace->tool, "diagnostics__probe")) {
        const char *status = mcp_string(data, "tcp_status", 16);
        if (!status || (strcmp(status, "connected") && strcmp(status, "timeout") && strcmp(status, "unreachable"))) {
            json_object_put(obj);
            return NULL;
        }
        text(obj, "tcp_status", status);
        json_object *elapsed = mcp_field(data, "elapsed_us", json_type_int);
        if (elapsed && json_object_get_int64(elapsed) >= 0) {
            json_object_object_add(obj, "elapsed_us", json_object_new_uint64(json_object_get_uint64(elapsed)));
        }
    } else {
        json_object_put(obj);
        return NULL;
    }
    return obj;
}

void live_response(const struct trace *trace, json_object *message)
{
    struct live_call *c = trace->live;
    if (!c) {
        return;
    }
    json_object *result = mcp_field(message, "result", json_type_object);
    if (result) {
        c->result = true;
        c->tool_error = json_object_get_boolean(mcp_field(result, "isError", json_type_boolean));
        c->continued = json_object_object_get_ex(result, "requestState", NULL);
        if (!c->tool_error && !c->continued) {
            json_object_object_add(c->row, "summary", summary(trace, result));
        }
    }
}

static const char *outcome(const struct live_call *c, const struct trace_details *d)
{
    if (d->interrupted) return "interrupted";
    if (d->http_status == 401 && c->invalid_token) return "auth_error";
    if (d->http_status == 403 && c->denied) return "denied";
    if (d->http_status >= 400) return "http_error";
    if (d->rpc_code) return "rpc_error";
    if (c->tool_error) return "tool_error";
    if (d->failed || c->continued || d->http_status < 200 || d->http_status >= 300) return "unknown";
    if (c->result || (c->method && (!strcmp(c->method, "initialize") ||
        !strcmp(c->method, "notifications/initialized") || !strcmp(c->method, "notifications/cancelled") ||
        !strcmp(c->method, "server/discover") || !strcmp(c->method, "ping")))) return "success";
    return "unknown";
}

void live_finish(struct trace *trace, const struct trace_details *details)
{
    struct live_call *c = trace->live;
    if (!c) {
        return;
    }
    trace->live = NULL;
    struct live_calls *owner = c->owner;
    json_object *row = c->row;
    struct trace_clock end = trace_now();
    text(row, "method", c->method);
    text(row, "tool", trace->tool);
    text(row, "trace_id", trace->trace_id);
    text(row, "span_id", trace->span_id);
    text(row, "parent_span_id", trace->parent_id);
    text(row, "decision", c->denied ? "DENY" : c->allowed ? "ALLOW" : NULL);
    text(row, "outcome", outcome(c, details));
    json_object_object_add(row, "at_ms", json_object_new_uint64(end.wall_ns / 1000000));
    json_object_object_add(row, "duration_us", json_object_new_uint64(end.mono_ns >= trace->start.mono_ns ?
                           (end.mono_ns - trace->start.mono_ns) / 1000 : 0));
    json_object_object_add(row, "http_status", details->http_status ? json_object_new_int(details->http_status) : NULL);
    json_object_object_add(row, "rpc_code", details->rpc_code ? json_object_new_int64(details->rpc_code) : NULL);
    json_object_object_add(row, "upstreams", c->upstreams);
    json_object_object_add(row, "upstreams_omitted", json_object_new_uint64(c->omitted));
    json_object_object_add(row, "seq", json_object_new_uint64(owner->latest + 1));
    free(c);
    size_t length = 0;
    if (!json_object_to_json_string_length(row, JSON_C_TO_STRING_PLAIN, &length) || length > ROW_LIMIT) {
        json_object_put(row);
        owner->dropped++;
        return;
    }
    size_t slot = owner->latest++ % CAPACITY;
    json_object_put(owner->rows[slot]);
    owner->rows[slot] = row;
}

static bool cursor(const char *uri, const char *epoch, uint64_t *after, bool *reset)
{
    static const char prefix[] = "/calls?epoch=";
    if (strncmp(uri, prefix, sizeof(prefix) - 1)) return false;
    const char *id = uri + sizeof(prefix) - 1;
    if (strspn(id, "0123456789abcdef") != 32 || strncmp(id + 32, "&after=", 7)) return false;
    const char *digits = id + 39;
    size_t n = strlen(digits);
    if (!n || n > 16 || (n > 1 && digits[0] == '0') || strspn(digits, "0123456789") != n) return false;
    *after = strtoull(digits, NULL, 10);
    *reset = strncmp(epoch, id, 32) != 0;
    return *after <= UINT64_C(9007199254740991);
}

void live_reply(struct evhttp_request *request, const struct live_calls *calls, const char *epoch)
{
    if (evhttp_request_get_command(request) != EVHTTP_REQ_GET) {
        evhttp_send_error(request, 405, NULL);
        return;
    }
    const char *uri = evhttp_request_get_uri(request);
    uint64_t latest = calls->latest, after = 0;
    bool first = !strcmp(uri, "/calls"), reset = false;
    if (evbuffer_get_length(evhttp_request_get_input_buffer(request)) ||
        (!first && (!cursor(uri, epoch, &after, &reset) || (!reset && after > latest)))) {
        evhttp_send_error(request, 400, NULL);
        return;
    }
    uint64_t before = latest > CAPACITY ? latest - CAPACITY : 0;
    if (first || reset) after = latest > PAGE ? latest - PAGE : 0;
    uint64_t lost = after < before ? before - after : 0;
    after += lost;
    json_object *result = json_object_new_object();
    json_object *rows = json_object_new_array_ext(PAGE);
    if (!result || !rows) {
        json_object_put(result);
        json_object_put(rows);
        evhttp_send_error(request, 500, NULL);
        return;
    }
    for (unsigned i = 0; i < PAGE && after < latest; i++) {
        json_object_array_add(rows, json_object_get(calls->rows[after++ % CAPACITY]));
    }
    text(result, "epoch", epoch);
    json_object_object_add(result, "capacity", json_object_new_int(CAPACITY));
    json_object_object_add(result, "oldest", json_object_new_uint64(latest ? before + 1 : 0));
    json_object_object_add(result, "latest", json_object_new_uint64(latest));
    json_object_object_add(result, "next", json_object_new_uint64(after));
    json_object_object_add(result, "more", json_object_new_boolean(after < latest));
    json_object_object_add(result, "reset", json_object_new_boolean(reset));
    json_object_object_add(result, "lost", json_object_new_uint64(lost));
    json_object_object_add(result, "dropped", json_object_new_uint64(calls->dropped));
    json_object_object_add(result, "calls", rows);
    evhttp_add_header(evhttp_request_get_output_headers(request), "Cache-Control", "no-store");
    evhttp_add_header(evhttp_request_get_output_headers(request), "X-Content-Type-Options", "nosniff");
    send_json(request, 200, result);
}
