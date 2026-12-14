#include "approval_worker.h"
#include "catalog_cursor.h"
#include "fault.h"
#include "legacy.h"
#include "mrtr.h"
#include "param_headers.h"
#include "proxy.h"
#include "live_calls.h"
#include "request_lifecycle.h"
#include "operation_ledger.h"
#include "security.h"
#include "subscriptions.h"
#include "upstream.h"

#include <event2/buffer.h>
#include <event2/bufferevent.h>
#include <errno.h>
#include <inttypes.h>
#include <openssl/crypto.h>
#include <poll.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

#define MAX_REQUESTS 32
#define STREAM_HIGH_WATER (64U * 1024U)
#define SECURE_RESULT_MAX (16U * 1024U)
#define CATALOG_PAGE_MAX 8U
#define CATALOG_CURSOR_MAX 256U

struct catalog_pages {
    json_object *first;
    json_object *seen[CATALOG_PAGE_MAX - 1];
    size_t continued;
    uint64_t expires_ns;
    bool public;
};

struct branch {
    struct proxy_request *owner;
    struct upstream_task *task;
    json_object *response;
    json_object *definition;
    struct catalog_pages *pages;
    json_object *catalog_tools[MCP_UPSTREAM_TOOLS_MAX];
    const char *rule_reasons[MCP_UPSTREAM_TOOLS_MAX];
    char approved_digest[TOOL_DIGEST_SIZE];
    struct approval_waiter *approval;
    struct event *retry_timer;
    unsigned retries;
    struct trace_clock inspection_started;
    size_t route_index;
    struct circuit_lease circuit_lease;
    int status;
    enum net_reason reason;
    uint64_t submitted_at;
    uint64_t reserved_at;
    uint64_t catalog_expires_ns;
    bool from_cache;
    bool transport_fault;
};

struct proxy_request {
    struct proxy *proxy;
    const struct route_config *routing;
    struct route_snapshot *snapshot;
    struct security_policy *policy;
    struct faults *faults;
    struct proxy_request *next;
    struct proxy_request *queue_next;
    struct net_buffer input;
    struct net_buffer output;
    bool queued;
    bool reserved;
    unsigned route_mask; /* Routes still waiting for first admission. */
    unsigned reserved_routes;
    const struct route_tool *selected_tool;
    struct trace_clock queued_at;
    uint64_t queue_expires;
    uint64_t expires;
    uint64_t fault_due_at;
    uint64_t waited_us;
    uint64_t upstream_us;
    struct evhttp_request *http;
    struct evhttp_connection *connection;
    struct event *peer_close;
    struct event *queue_peer_read;
    struct event *cancel;
    struct event *fault_timer;
    struct event *deadline_timer;
    json_object *id;
    json_object *call;
    struct branch branches[MCP_UPSTREAMS_MAX];
    unsigned count;
    unsigned pending;
    enum request_state state;
    bool list;
    uint64_t sequence;
    bool fault_selected;
    bool sse;
    bool secure_result;
    bool business_submitted;
    bool business_response;
    bool business_success;
    bool operation_fenced;
    struct operation_entry operation;
    const struct mrtr_rule *mrtr_rule;
    struct mrtr_ticket *mrtr_ticket;
    bool mrtr_forms;
    const char *mrtr_url;
    unsigned mrtr_round;
    uint64_t mrtr_expires, mrtr_deadline;
    unsigned char mrtr_actor[MCP_MRTR_PRINCIPAL_BYTES];
    struct fault_effect fault;
    struct fault_workflow workflow;
    json_object *reordered;
    struct trace trace;
    struct trace_clock response_start;
    struct trace_clock fault_start;
    struct trace_details response;
    bool fault_applied;
    bool fault_blocked;
    char legacy_session[LEGACY_SESSION_SIZE];
    struct legacy_stream legacy_stream;
};

void send_json(struct evhttp_request *request, int status, json_object *message)
{
    legacy_shape_response(request, message);
    struct evbuffer *buffer = evbuffer_new();
    const char *data = message ? json_object_to_json_string_ext(message, JSON_C_TO_STRING_PLAIN) : NULL;
    if (buffer && data && evbuffer_add(buffer, data, strlen(data)) == 0 &&
        evhttp_add_header(evhttp_request_get_output_headers(request), "Content-Type",
                          "application/json") == 0) {
        evhttp_send_reply(request, status, NULL, buffer);
    } else {
        evhttp_send_error(request, 500, NULL);
    }
    if (buffer) {
        evbuffer_free(buffer);
    }
    json_object_put(message);
}

static const struct route_tool *find_tool(const struct proxy *proxy, const char *name, size_t *upstream)
{
    for (size_t i = 0; i < MCP_UPSTREAMS_MAX; i++) {
        if (!proxy->routing->ports[i]) {
            continue;
        }
        const struct route_binding *binding = &proxy->routing->bindings[i];
        for (size_t j = 0; j < binding->tool_count; j++) {
            if (!strcmp(name, binding->tools[j].public_name)) {
                if (upstream) {
                    *upstream = i;
                }
                return &binding->tools[j];
            }
        }
    }
    return NULL;
}

const char *proxy_tool_name(const struct proxy *proxy, const char *name)
{
    const struct route_tool *tool = find_tool(proxy, name, NULL);
    return tool ? tool->public_name : NULL;
}

bool proxy_registered(const struct proxy *proxy, const char *name)
{
    return find_tool(proxy, name, NULL) != NULL;
}

static void dispatch_waiters(evutil_socket_t fd, short events, void *context);
static void expire_request(evutil_socket_t fd, short events, void *context);

static void wake_queue(struct proxy *proxy)
{
    if (proxy->queued_head && proxy->dispatch_queue) {
        event_active(proxy->dispatch_queue, EV_TIMEOUT, 0);
    }
}

static void remove_waiter(struct proxy_request *request)
{
    if (!request->queued) {
        return;
    }
    struct proxy *p = request->proxy;
    struct proxy_request *previous = NULL;
    for (struct proxy_request *cur = p->queued_head; cur != request; cur = cur->queue_next) {
        previous = cur;
    }
    if (previous) {
        previous->queue_next = request->queue_next;
    } else {
        p->queued_head = request->queue_next;
    }
    if (p->queued_tail == request) {
        p->queued_tail = previous;
    }
    request->queue_next = NULL;
    if (request->queue_peer_read) {
        event_free(request->queue_peer_read);
        request->queue_peer_read = NULL;
    }
    request->queued = false;
    p->stats.queued--;
    request->waited_us = (trace_now().mono_ns - request->queued_at.mono_ns) / 1000;
    p->stats.queue_wait_us += request->waited_us;
    p->stats.queue_completed++;
    if (request->trace.sink) {
        struct trace queued = trace_child(&request->trace, request->queued_at);
        trace_finish(&queued, "mcp.gateway.queue", 1, (struct trace_details){0});
    }
}

void route_snapshot_release(struct route_snapshot *snapshot)
{
    if (snapshot && --snapshot->references == 0) {
        security_policy_free(snapshot->policy);
        free(snapshot->principals);
        fault_free(snapshot->faults);
        free(snapshot);
    }
}

static void cancel_branch(struct branch *branch)
{
    struct proxy *proxy = branch->owner->proxy;
    if (branch->retry_timer) {
        event_free(branch->retry_timer);
        branch->retry_timer = NULL;
    }
    if (branch->task) {
        circuit_cancel(&proxy->circuits[branch->route_index], &proxy->circuit_limits,
                       branch->circuit_lease, trace_now().mono_ns);
        upstream_cancel(branch->task);
        branch->task = NULL;
    }
}

static void release_route(struct branch *branch)
{
    struct proxy_request *request = branch->owner;
    struct proxy *proxy = request->proxy;
    size_t route = branch->route_index;
    request->reserved_routes &= ~(1U << route);
    proxy->reserved[route]--;
    if (proxy->single_refresh && request->list && request->routing == proxy->routing) {
        proxy->refreshing_routes &= ~(1U << route);
    }
    if (proxy->expose_metrics || proxy->adaptive_branches) {
        uint64_t occupied = trace_now().mono_ns - branch->reserved_at;
        if (proxy->expose_metrics) {
            proxy->stats.slot_occupied_ns[route] += occupied;
        }
        if (proxy->adaptive_branches && request->routing == proxy->routing &&
            branch->status == 200 && !branch->from_cache) {
            uint64_t *sample = request->list ? proxy->last_catalog_ns : proxy->last_call_ns;
            sample[route] = occupied;
        }
    }
}

static void release_request(struct proxy_request *request)
{
    mrtr_release(request->mrtr_ticket);
    for (unsigned i = 0; i < request->count; i++) {
        approval_cancel(request->branches[i].approval);
        cancel_branch(&request->branches[i]);
        json_object_put(request->branches[i].response);
        json_object_put(request->branches[i].definition);
        struct catalog_pages *pages = request->branches[i].pages;
        if (pages) {
            for (size_t j = 0; j < pages->continued; j++) {
                json_object_put(pages->seen[j]);
            }
            json_object_put(pages->first);
            free(pages);
        }
    }
    if (request->peer_close) {
        event_free(request->peer_close);
    }
    if (request->cancel) {
        event_free(request->cancel);
    }
    if (request->fault_timer) {
        event_free(request->fault_timer);
    }
    json_object_put(request->reordered);
    struct proxy_request **entry = &request->proxy->active;
    while (*entry != request) {
        entry = &(*entry)->next;
    }
    *entry = request->next;
    struct proxy *p = request->proxy;
    p->count--;
    remove_waiter(request);
    if (request->reserved) {
        p->stats.active--;
        for (unsigned i = 0; i < request->count; i++) {
            struct branch *branch = &request->branches[i];
            if (request->reserved_routes & (1U << branch->route_index)) {
                release_route(branch);
            }
        }
    }
    net_buffer_detach(&request->input);
    net_buffer_detach(&request->output);
    if (request->queue_peer_read) {
        event_free(request->queue_peer_read);
    }
    if (request->deadline_timer) {
        event_free(request->deadline_timer);
    }
    wake_queue(p);
    json_object_put(request->id);
    json_object_put(request->call);
    route_snapshot_release(request->snapshot);
    free(request);
}

static void trace_policy(struct proxy *proxy, const struct trace *parent, struct trace_clock start,
                         const char *reason, const char *upstream)
{
    live_policy(parent, reason);
    if (reason) {
        proxy->stats.security_denied++;
    } else {
        proxy->stats.security_allowed++;
    }
    if (parent->sink) {
        struct trace t = trace_child(parent, start);
        trace_finish(&t, "mcp.security.inspect", 1, (struct trace_details){
            .decision = reason ? "DENY" : "ALLOW", .reason = reason, .upstream = upstream,
            .failed = reason != NULL});
    }
}

/* Only annotate rejections created here. Upstream error fields are untrusted
 * and must not be interpreted as gateway decisions, even if their text matches. */
static json_object *local_rejection(const struct proxy_request *request, const char *reason)
{
    live_policy(&request->trace, reason);
    return security_error(request->id, reason);
}

static void note_response(struct proxy_request *request, int status, size_t bytes, json_object *message)
{
    if (!request->trace.sink) {
        return;
    }
    if (!request->response_start.mono_ns) {
        request->response_start = trace_now();
        request->response.first_byte_us =
            (request->response_start.mono_ns - request->trace.start.mono_ns) / 1000;
    }
    request->response.http_status = status;
    request->response.bytes += bytes;
    request->response.rpc_code = trace_error_code(message);
    live_response(&request->trace, message);
    json_object *result = mcp_field(message, "result", json_type_object);
    request->response.failed |= status >= 400 || request->response.rpc_code != 0 ||
        json_object_get_boolean(mcp_field(result, "isError", json_type_boolean));
}

static void publish_queue_time(struct proxy_request *request)
{
    if (request->proxy->expose_metrics) {
        char us[32];
        snprintf(us, sizeof(us), "%" PRIu64, request->waited_us);
        evhttp_add_header(evhttp_request_get_output_headers(request->http), "Mcpguard-Queue-Us", us);
        if (request->state != FORWARDING) {
            snprintf(us, sizeof(us), "%" PRIu64, request->upstream_us);
            evhttp_add_header(evhttp_request_get_output_headers(request->http), "Mcpguard-Upstream-Us", us);
        }
    }
}

static void send_traced_json(struct proxy_request *request, int status, json_object *message)
{
    if (request->trace.sink && message) {
        legacy_shape_response(request->http, message);
        const char *body = json_object_to_json_string_ext(message, JSON_C_TO_STRING_PLAIN);
        note_response(request, status, strlen(body), message);
    }
    request->response.response_commit = "final";
    publish_queue_time(request);
    send_json(request->http, status, message);
}

static void finish_request_trace(struct proxy_request *request, bool interrupted)
{
    remove_waiter(request);
    /* Upstream cancellation emits spans. Finish those children before the request terminal. */
    for (unsigned i = 0; i < request->count; i++) {
        cancel_branch(&request->branches[i]);
    }
    struct net_stats *stats = &request->proxy->stats;
    stats->finished++;
    stats->request_us += (trace_now().mono_ns - request->trace.start.mono_ns) / 1000;
    if (request->fault_applied) {
        stats->fault_applied++;
    }
    if (request->operation_fenced) {
        if (!request->business_submitted) {
            request->operation.state = OPERATION_CANCELLED_BEFORE_DISPATCH;
        } else if (!request->business_response) {
            request->operation.state = OPERATION_UNKNOWN;
        } else {
            request->operation.state = request->business_success ? OPERATION_CONFIRMED_SUCCESS : OPERATION_CONFIRMED_FAILURE;
        }
        if (!approval_submit_operation(request->proxy->approvals, &request->operation, NULL, NULL)) {
            fputs("operation_ledger=terminal_update_unavailable\n", stderr);
        }
    }
    if (!request->trace.sink) {
        return;
    }
    struct trace_details details = request->response;
    details.failed |= interrupted;
    details.interrupted = interrupted;
    for (unsigned i = 0; i < request->count; i++) {
        details.retries += request->branches[i].retries;
    }
    if (request->business_submitted) {
        details.tool_outcome = request->business_response ? "response_received" : "unknown";
    }
    if (request->selected_tool) {
        details.tool_effect = route_effect_name(request->selected_tool->effect);
    }
    if (request->operation.scope[0]) {
        details.logical_operation = request->operation.scope;
    }
    if (details.stream_mode && !details.response_commit) {
        details.response_commit = "uncommitted";
    }
    if (request->fault_selected) {
        static const char *const points[] = {"post_response", "pre_request", "response_event", "wire_output",
                                             "upstream_connect", "response_headers"};
        static const char *const directions[] = {"request", "response", "event"};
        struct trace fault = trace_child(&request->trace, request->fault_start);
        trace_finish(&fault, "mcp.fault.evaluate", 1, (struct trace_details){
            .fault_rule = request->fault.rule_id, .fault_type = (int)request->fault.action,
            .fault_value = request->fault.value,
            .fault_applied = request->fault_applied,
            .fault_point = points[request->fault.point], .fault_direction = directions[request->fault.direction],
            .fault_workflow = request->fault.workflow_key ? &request->workflow : NULL,
            .fault_seed = request->fault.seed, .fault_sequence = request->sequence, .interrupted = interrupted,
            .decision = request->fault_blocked ? "blocked" : request->fault_applied ? "applied" :
                        interrupted ? "cancelled" : "selected",
            .failed = interrupted});
        if (request->fault_applied) {
            details.fault_applied = true;
            details.fault_rule = request->fault.rule_id;
            details.fault_type = (int)request->fault.action;
        }
    }
    if (request->response_start.mono_ns) {
        struct trace response = trace_child(&request->trace, request->response_start);
        trace_finish(&response, "mcp.gateway.respond", 1, details);
    }
    live_finish(&request->trace, &details);
    trace_finish(&request->trace, "mcp.gateway.receive", 2, details);
}

static void send_complete(struct evhttp_request *http, void *context)
{
    (void)http;
    struct proxy_request *request = context;
    request->state = COMPLETED;
    finish_request_trace(request, false);
    evhttp_connection_set_closecb(request->connection, NULL, NULL);
    release_request(request);
}

static void cancel_ready(evutil_socket_t fd, short events, void *context)
{
    (void)fd;
    (void)events;
    struct proxy_request *request = context;
    finish_request_trace(request, true);
    net_buffer_detach(&request->input);
    evhttp_request_free(request->http);
    release_request(request);
}

static void on_connection_close(struct evhttp_connection *connection, void *context)
{
    (void)connection;
    struct proxy_request *request = context;
    net_buffer_detach(&request->output);
    request->connection = NULL;
    if (request->state != FAILED) {
        request->state = CANCELLED;
        request->proxy->stats.cancelled++;
        if (request->queued) {
            request->proxy->stats.queued_cancelled++;
        }
    }
    event_del(request->peer_close);
    event_active(request->cancel, EV_TIMEOUT, 0);
}

static void on_peer_close(evutil_socket_t fd, short events, void *context)
{
    (void)fd;
    (void)events;
    struct proxy_request *request = context;
    if (request->connection) {
        evhttp_connection_free(request->connection);
    }
}

/* A queued request has no ongoing writes to expose a TCP reset to evhttp. Peek
 * once on read readiness without consuming pipelined HTTP bytes. */
static void on_queued_peer_read(evutil_socket_t fd, short events, void *context)
{
    (void)events;
    struct proxy_request *r = context;
    char byte;
    ssize_t observed = recv(fd, &byte, 1, MSG_PEEK | MSG_DONTWAIT);
    if (r->connection && (observed == 0 ||
        (observed < 0 && errno != EAGAIN && errno != EWOULDBLOCK && errno != EINTR))) {
        evhttp_connection_free(r->connection);
    }
}

void proxy_shutdown(struct proxy *proxy)
{
    if (proxy->dispatch_queue) {
        event_free(proxy->dispatch_queue);
        proxy->dispatch_queue = NULL;
    }
    if (proxy->lag_tick) {
        event_free(proxy->lag_tick);
    }
    while (proxy->active) {
        struct proxy_request *request = proxy->active;
        if (request->connection) {
            evhttp_connection_free(request->connection);
        }
        cancel_ready(-1, 0, request);
    }
    for (unsigned i = 0; i < MCP_UPSTREAMS_MAX; i++) {
        json_object_put(proxy->catalog[i].result);
    }
    route_snapshot_release(proxy->snapshot);
    mrtr_close(proxy->mrtr);
    subscriptions_close(proxy->subscriptions);
    catalog_cursors_close(proxy->catalog_cursors);
    /* Keep cancellation cleanup independent of stderr backpressure. The counter
     * and per-request traces remain live. Only summarize after the loop stops. */
    struct pollfd log = {.fd = STDERR_FILENO, .events = POLLOUT};
    if (proxy->stats.cancelled && poll(&log, 1, 0) > 0 && log.revents == POLLOUT) {
        fprintf(stderr, "request=cancelled count=%" PRIu64 " queued=%" PRIu64 "\n",
                proxy->stats.cancelled, proxy->stats.queued_cancelled);
    }
}

bool proxy_legacy_active(const struct proxy *proxy, const char *session, json_object *id)
{
    for (const struct proxy_request *r = proxy->active; r; r = r->next) {
        if (r->connection && !strcmp(r->legacy_session, session) && json_object_equal(id, r->id)) {
            return true;
        }
    }
    return false;
}

void proxy_cancel_legacy(struct proxy *proxy, const char *session, json_object *id)
{
    for (struct proxy_request *r = proxy->active; r; r = r->next) {
        if (r->connection && !strcmp(r->legacy_session, session) &&
            (!id || json_object_equal(id, r->id))) {
            evhttp_connection_free(r->connection);
        }
    }
}

static bool stream_ready(void *context)
{
    const struct branch *branch = context;
    const struct proxy_request *request = branch->owner;
    if (request_callback_check(request->state, request->connection != NULL, 0, 0, true) != REQUEST_CALLBACK_RUN) {
        return false;
    }
    struct bufferevent *buffer = evhttp_connection_get_bufferevent(request->connection);
    return evbuffer_get_length(bufferevent_get_output(buffer)) < STREAM_HIGH_WATER;
}

static void stream_drain(struct evhttp_connection *connection, void *context)
{
    struct branch *branch = context;
    if (branch->owner->state == FAILED) {
        evhttp_connection_free(connection);
        return;
    }
    upstream_resume(branch->task);
}

static bool emit_event(void *context, json_object *message)
{
    struct branch *branch = context;
    struct proxy_request *request = branch->owner;
    if (request_callback_check(request->state, request->connection != NULL,
                               trace_now().mono_ns, request->expires, true) != REQUEST_CALLBACK_RUN) {
        return false;
    }
    legacy_shape_response(request->http, message);
    struct evbuffer *event = evbuffer_new();
    if (!event || evbuffer_add_printf(event, "data: %s\n\n",
        json_object_to_json_string_ext(message, JSON_C_TO_STRING_PLAIN)) < 0) {
        if (event) {
            evbuffer_free(event);
        }
        return false;
    }
    if (request->state == FORWARDING) {
        struct evkeyvalq *headers = evhttp_request_get_output_headers(request->http);
        evhttp_add_header(headers, "Content-Type", "text/event-stream");
        evhttp_add_header(headers, "X-Accel-Buffering", "no");
        publish_queue_time(request);
        evhttp_send_reply_start(request->http, 200, NULL);
        request->response.response_commit = "headers";
        request->state = STREAMING;
    }
    if (request->legacy_session[0]) {
        legacy_tag_event(request->proxy->legacy, request->legacy_session, &request->legacy_stream, event);
    }
    note_response(request, 200, evbuffer_get_length(event), message);
    evhttp_send_reply_chunk_with_cb(request->http, event, stream_drain, branch);
    request->response.response_commit = "event";
    request->response.stream_events++;
    evbuffer_free(event);
    return true;
}

static bool catalog_entries(const struct route_binding *binding, json_object *response,
                             json_object *found[MCP_UPSTREAM_TOOLS_MAX])
{
    json_object *result = mcp_field(response, "result", json_type_object);
    json_object *tools = mcp_field(result, "tools", json_type_array);
    json_object *cursor = NULL;
    if (!tools || json_object_object_get_ex(result, "nextCursor", &cursor) ||
        json_object_array_length(tools) > binding->tool_count) {
        return false;
    }
    for (size_t i = 0; i < json_object_array_length(tools); i++) {
        json_object *tool = json_object_array_get_idx(tools, i);
        const char *name = mcp_string(tool, "name", MCP_NAME_MAX);
        if (!name || !mcp_field(tool, "inputSchema", json_type_object)) {
            return false;
        }
        size_t slot = 0;
        while (slot < binding->tool_count && strcmp(name, binding->tools[slot].upstream_name)) {
            slot++;
        }
        if (slot == binding->tool_count || found[slot]) {
            return false;
        }
        found[slot] = tool;
    }
    return true;
}

static void audit_block(const char *tool, const char *reason)
{
    fprintf(stderr, "security=DENY tool=%s reason=%s\n", tool, reason);
}

static bool mirror_parameters(const struct branch *branch, const char *name)
{
    const struct proxy_request *request = branch->owner;
    const char *enabled = request->proxy->param_header_tool;
    return enabled && !strcmp(enabled, name) && !request->legacy_session[0] &&
        !request->routing->legacy_upstream[branch->route_index];
}

static const char *assess_definition(struct branch *branch, const char *name, json_object *tool)
{
    struct security *security = branch->owner->proxy->security;
    const char *reason = tool ? security_inspect(branch->owner->policy, SECURITY_CATALOG, name, tool) : NULL;
    if (tool && !reason && security_mode(security) == SECURITY_FULL) {
        json_object *output = NULL;
        json_object *input = mcp_field(tool, "inputSchema", json_type_object);
        struct mcp_param_headers headers;
        bool supported = mirror_parameters(branch, name) ?
            security_parameter_schema_supported(input) && mcp_param_collect(input, NULL, &headers) :
            security_schema_supported(input);
        if (!supported ||
            (json_object_object_get_ex(tool, "outputSchema", &output) &&
             !security_schema_supported(output))) {
            reason = "schema_unsupported";
        }
    }
    return reason;
}

static bool catalog_cache_enabled(const struct proxy_request *request, size_t index)
{
    return request->routing == request->proxy->routing &&
           request->routing->bindings[index].catalog_cache_ms &&
           !request->routing->legacy_upstream[index] &&
           security_mode(request->proxy->security) == SECURITY_OFF;
}

static uint64_t catalog_expiry(int64_t ttl_ms, uint64_t now)
{
    if (ttl_ms <= 0) {
        return now;
    }
    return (uint64_t)ttl_ms > (UINT64_MAX - now) / 1000000 ? UINT64_MAX : now + (uint64_t)ttl_ms * 1000000;
}

static void remember_catalog(struct branch *branch)
{
    struct proxy *proxy = branch->owner->proxy;
    size_t index = branch->route_index;
    if (branch->from_cache || !branch->owner->routing->registry) {
        return;
    }
    json_object *result = mcp_field(branch->response, "result", json_type_object);
    const char *scope = mcp_string(result, "cacheScope", 16);
    int64_t ttl_ms = json_object_get_int64(mcp_field(result, "ttlMs", json_type_int));
    uint64_t now = trace_now().mono_ns;
    if (scope && !strcmp(scope, "public") && ttl_ms > 0) {
        branch->catalog_expires_ns = branch->pages ? branch->pages->expires_ns : catalog_expiry(ttl_ms, now);
    }
    if (!catalog_cache_enabled(branch->owner, index)) {
        return;
    }
    struct catalog_cache *cache = &proxy->catalog[index];
    json_object_put(cache->result);
    *cache = (struct catalog_cache){0};

    if (branch->catalog_expires_ns <= now) {
        return;
    }
    unsigned maximum = branch->owner->routing->bindings[index].catalog_cache_ms;
    uint64_t limit = catalog_expiry(maximum, now);
    json_object *copy = NULL;
    if (json_object_deep_copy(result, &copy, NULL) == 0) {
        cache->result = copy;
        cache->expires_ns = branch->catalog_expires_ns < limit ? branch->catalog_expires_ns : limit;
    }
}

static json_object *cached_catalog(struct branch *branch)
{
    struct proxy_request *owner = branch->owner;
    struct proxy *proxy = owner->proxy;
    size_t index = branch->route_index;
    if (!catalog_cache_enabled(owner, index)) {
        return NULL;
    }
    struct catalog_cache *cache = &proxy->catalog[index];
    uint64_t now = trace_now().mono_ns;
    if (!cache->result) {
        return NULL;
    }
    if (now >= cache->expires_ns) {
        json_object_put(cache->result);
        *cache = (struct catalog_cache){0};
        return NULL;
    }
    json_object *copy = NULL;
    if (json_object_deep_copy(cache->result, &copy, NULL) != 0) {
        return NULL;
    }
    json_object_object_add(copy, "ttlMs", json_object_new_uint64((cache->expires_ns - now) / 1000000));
    json_object *response = json_object_new_object();
    if (!response) {
        json_object_put(copy);
        return NULL;
    }
    json_object_object_add(response, "jsonrpc", json_object_new_string("2.0"));
    json_object_object_add(response, "id", json_object_get(owner->id));
    json_object_object_add(response, "result", copy);
    branch->from_cache = true;
    branch->catalog_expires_ns = cache->expires_ns;
    proxy->stats.catalog_cache_hits++;
    return response;
}

static bool rewrite_catalog(struct branch *branch, const char *const *reasons)
{
    struct proxy *proxy = branch->owner->proxy;
    const struct route_binding *binding = &branch->owner->routing->bindings[branch->route_index];
    remember_catalog(branch);
    enum security_mode mode = security_mode(proxy->security);
    json_object *result = mcp_field(branch->response, "result", json_type_object);
    json_object *visible = json_object_new_array_ext((int)binding->tool_count);
    if (!visible) {
        return false;
    }
    if (mode != SECURITY_OFF) {
        json_object_object_add(result, "ttlMs", json_object_new_int(0));
        json_object_object_add(result, "cacheScope", json_object_new_string("private"));
    }
    for (size_t i = 0; i < binding->tool_count; i++) {
        const char *name = binding->tools[i].public_name;
        json_object *tool = branch->catalog_tools[i];
        if (!security_principal_allows(branch->owner->trace.principal, name)) {
            continue;
        }
        if (mode != SECURITY_FULL && route_effect_requires_full(binding->tools[i].effect)) {
            continue;
        }
        if (mode != SECURITY_OFF) {
            const char *reason = branch->rule_reasons[i] ? branch->rule_reasons[i] : reasons[i];
            struct trace trace = branch->owner->trace;
            trace.tool = name;
            trace_policy(proxy, &trace, branch->inspection_started, reason, binding->server);
            if (reason) {
                audit_block(name, reason);
                continue;
            }
        }
        if (!tool) {
            continue;
        }
        json_object *public_name = json_object_new_string(name);
        if (!public_name || json_object_object_add(tool, "name", public_name) != 0) {
            json_object_put(public_name);
            json_object_put(visible);
            return false;
        }
        if (mode == SECURITY_FULL) {
            security_mark_untrusted(tool, name);
        }
        if (json_object_array_add(visible, json_object_get(tool)) != 0) {
            json_object_put(tool);
            json_object_put(visible);
            return false;
        }
    }
    if (json_object_object_add(result, "tools", visible) != 0) {
        json_object_put(visible);
        return false;
    }
    return true;
}

static bool forward_notification(void *context, json_object *message)
{
    struct branch *branch = context;
    if (branch->owner->secure_result) {
        return true;
    }
    struct proxy *proxy = branch->owner->proxy;
    struct security *security = proxy->security;
    const char *name = branch->owner->selected_tool->public_name;
    const char *reason = security_inspect(branch->owner->policy, SECURITY_OUTPUT, name, message);
    if (reason) {
        audit_block(name, reason);
        return true;
    }
    if (security_mode(security) == SECURITY_FULL) {
        const char *method = mcp_string(message, "method", 64);
        if (!method || strcmp(method, "notifications/progress")) {
            return true;
        }
        json_object *params = mcp_field(message, "params", json_type_object);
        json_object *expected = NULL;
        json_object *actual = NULL;
        json_object *original = mcp_field(branch->owner->call, "params", json_type_object);
        json_object *meta = mcp_field(original, "_meta", json_type_object);
        if (!json_object_object_get_ex(meta, "progressToken", &expected) ||
            !json_object_object_get_ex(params, "progressToken", &actual) ||
            !(json_object_is_type(actual, json_type_int) || json_object_is_type(actual, json_type_string)) ||
            !json_object_equal(expected, actual)) {
            return true;
        }
        security_mark_untrusted(params, name);
    }
    struct proxy_request *request = branch->owner;
    if (request->reordered) {
        bool ok = proxy->faults_stopped ? emit_event(branch, request->reordered) && emit_event(branch, message) :
                                         emit_event(branch, message) && emit_event(branch, request->reordered);
        json_object_put(request->reordered);
        request->reordered = NULL;
        return ok;
    }
    if (proxy->faults_stopped || request->fault_selected ||
        !fault_pick(request->faults, FAULT_EVENT, name, request->id,
                    request->sequence, message, &request->workflow, &request->fault)) {
        return emit_event(context, message);
    }
    request->fault_start = trace_now();
    request->fault_selected = true;
    request->fault_applied = true;
    switch (request->fault.action) {
    case FAULT_CUT:
        emit_event(branch, message);
        return false;
    case FAULT_DUPLICATE:
        return emit_event(branch, message) && emit_event(branch, message);
    case FAULT_REORDER:
        request->reordered = json_object_get(message);
        return true;
    default:
        return emit_event(branch, message);
    }
}

static json_object *merge_catalogs(struct proxy_request *request)
{
    json_object *response = mcp_discover(request->id);
    json_object *result = mcp_field(response, "result", json_type_object);
    json_object_object_del(result, "supportedVersions");
    json_object_object_del(result, "capabilities");
    json_object *tools = json_object_new_array();
    json_object_object_add(result, "tools", tools);
    int64_t ttl = INT64_MAX;
    uint64_t now = trace_now().mono_ns;
    bool public = true;
    bool success = false;
    for (unsigned i = 0; i < request->count; i++) {
        json_object *body = mcp_field(request->branches[i].response, "result", json_type_object);
        if (!body) {
            ttl = 0;
            public = false;
            continue;
        }
        success = true;
        json_object *entries = mcp_field(body, "tools", json_type_array);
        for (size_t j = 0; j < json_object_array_length(entries); j++) {
            json_object_array_add(tools, json_object_get(json_object_array_get_idx(entries, j)));
        }
        int64_t lifetime = json_object_get_int64(mcp_field(body, "ttlMs", json_type_int));
        /* Public branches can finish well before their siblings. Never renew
         * a cached or paginated result just because the merge ran later. */
        uint64_t expires = request->branches[i].catalog_expires_ns;
        if (expires) {
            int64_t remaining = expires > now ? (int64_t)((expires - now) / 1000000) : 0;
            if (remaining < lifetime) {
                lifetime = remaining;
            }
        }
        if (lifetime < 0) {
            lifetime = 0;
        }
        if (lifetime < ttl) {
            ttl = lifetime;
        }
        const char *scope = mcp_string(body, "cacheScope", 16);
        public = public && scope && strcmp(scope, "public") == 0;
    }
    if (!success) {
        json_object_put(response);
        return NULL;
    }
    json_object_object_add(result, "ttlMs", json_object_new_int64(ttl));
    json_object_object_add(result, "cacheScope", json_object_new_string(public ? "public" : "private"));
    return response;
}

static void call_reply(struct proxy_request *request)
{
    struct branch *branch = &request->branches[0];
    if (request->reordered) {
        emit_event(branch, request->reordered);
        json_object_put(request->reordered);
        request->reordered = NULL;
    }
    if (request->state == STREAMING || request->sse) {
        if (branch->response && emit_event(branch, branch->response)) {
            if (request->legacy_session[0] && !request->fault_applied) {
                legacy_complete_stream(request->proxy->legacy, request->legacy_session, request->legacy_stream);
            }
            request->state = DRAINING;
            request->response.response_commit = "final";
            evhttp_send_reply_end(request->http);
        } else {
            request->state = FAILED;
            struct bufferevent *buffer = evhttp_connection_get_bufferevent(request->connection);
            if (evbuffer_get_length(bufferevent_get_output(buffer)) == 0) {
                evhttp_connection_free(request->connection);
            }
        }
        return;
    }
    json_object *reply = json_object_get(branch->response);
    if (!reply) {
        const char *reason = branch->status == 504 ? "Upstream timeout" : "Invalid or unavailable upstream";
        reply = mcp_error(request->id, -32603, reason, NULL);
    }
    request->state = DRAINING;
    if (branch->status >= 500) {
        net_response_reason(&request->proxy->stats, request->http, branch->reason);
    }
    send_traced_json(request, branch->status, reply);
}

void proxy_stop_faults(struct proxy *proxy)
{
    proxy->faults_stopped = true;
    struct proxy_request *request = proxy->active;
    while (request) {
        struct proxy_request *next = request->next;
        if (request->connection && request->fault_timer &&
            event_pending(request->fault_timer, EV_TIMEOUT, NULL)) {
            event_del(request->fault_timer);
            if (request->expires && trace_now().mono_ns >= request->expires) {
                expire_request(-1, 0, request);
            } else {
                call_reply(request);
            }
        }
        request = next;
    }
}
static void fault_due(evutil_socket_t fd, short events, void *context)
{
    (void)fd;
    (void)events;
    struct proxy_request *request = context;
    uint64_t now = trace_now().mono_ns;
    enum request_callback_action action = request_callback_check(request->state, request->connection != NULL,
                                                                 now, request->expires, true);
    if (action == REQUEST_CALLBACK_EXPIRE) {
        expire_request(-1, 0, request);
    } else if (action == REQUEST_CALLBACK_RUN && now < request->fault_due_at) {
        /* A timer may use a cached reactor timestamp. Recheck the real not-before time. */
        uint64_t delay_us = (request->fault_due_at - now + 999) / 1000;
        struct timeval delay = {.tv_sec = (long)(delay_us / 1000000), .tv_usec = (long)(delay_us % 1000000)};
        if (evtimer_add(request->fault_timer, &delay) != 0) {
            request->state = FAILED;
            evhttp_connection_free(request->connection);
        }
    } else if (action == REQUEST_CALLBACK_RUN && request->fault.action == FAULT_TIMEOUT) {
        request->state = FAILED;
        evhttp_connection_free(request->connection);
    } else if (action == REQUEST_CALLBACK_RUN) {
        call_reply(request);
    }
}

static void fault_reply(struct proxy_request *request)
{
    struct branch *branch = &request->branches[0];
    enum fault_action action = request->fault.action;
    request->fault_applied = true;
    if (action == FAULT_DELAY || action == FAULT_TIMEOUT) {
        unsigned ms = request->fault.value;
        request->fault_due_at = trace_now().mono_ns + (uint64_t)ms * 1000000;
        struct timeval delay = {.tv_sec = ms / 1000U, .tv_usec = (ms % 1000U) * 1000U};
        request->fault_timer = evtimer_new(request->proxy->base, fault_due, request);
        if (request->fault_timer && evtimer_add(request->fault_timer, &delay) == 0) {
            return;
        }
        json_object_put(branch->response);
        request->fault_applied = false;
        branch->response = mcp_error(request->id, -32603, "Fault timer unavailable", NULL);
        branch->status = 503;
        branch->reason = NET_INTERNAL;
    } else if (action == FAULT_DROP) {
        request->state = FAILED;
        evhttp_connection_free(request->connection);
        return;
    } else if (action == FAULT_HTTP || action == FAULT_RPC) {
        json_object_put(branch->response);
        branch->response = mcp_error(request->id, -32603, "Synthetic gateway fault", NULL);
        branch->status = action == FAULT_HTTP ? (int)request->fault.value : 200;
        branch->reason = branch->status == 503 ? NET_FAULT_503 : NET_OK;
    } else if (action == FAULT_BAD_JSON) {
        struct evbuffer *bad = evbuffer_new();
        bool event = request->state == STREAMING;
        const char *body = event ? "data: {\n\n" : "{";
        if (!bad || evbuffer_add(bad, body, strlen(body)) != 0) {
            if (bad) {
                evbuffer_free(bad);
            }
            request->state = FAILED;
            evhttp_connection_free(request->connection);
            return;
        }
        request->state = DRAINING;
        note_response(request, 200, strlen(body), NULL);
        request->response.failed = true;
        if (event) {
            evhttp_send_reply_chunk(request->http, bad);
            request->response.response_commit = "final";
            evhttp_send_reply_end(request->http);
        } else {
            evhttp_add_header(evhttp_request_get_output_headers(request->http), "Content-Type", "application/json");
            evhttp_send_reply(request->http, 200, NULL, bad);
        }
        evbuffer_free(bad);
        return;
    } else if (action == FAULT_TOOL_ERROR || action == FAULT_MUTATE) {
        if (action == FAULT_TOOL_ERROR) {
            json_object_put(branch->response);
            branch->response = mcp_discover(request->id);
            json_object *result = mcp_field(branch->response, "result", json_type_object);
            json_object_object_del(result, "supportedVersions");
            json_object_object_del(result, "capabilities");
            json_object_object_add(result, "isError", json_object_new_boolean(true));
            branch->status = 200;
            branch->reason = NET_OK;
        }
        json_object *result = mcp_field(branch->response, "result", json_type_object);
        if (result) {
            const char *text = action == FAULT_TOOL_ERROR ? "Synthetic tool failure" : "Synthetic response mutation";
            json_object *content = json_object_new_array();
            json_object *block = json_object_new_object();
            json_object_object_add(block, "type", json_object_new_string("text"));
            json_object_object_add(block, "text", json_object_new_string(text));
            json_object_array_add(content, block);
            json_object_object_add(result, "content", content);
        }
    }
    call_reply(request);
}

static uint64_t request_deadline(const struct proxy_request *request)
{
    if (request->queue_expires && (!request->expires || request->queue_expires < request->expires)) {
        return request->queue_expires;
    }
    return request->expires;
}

static bool request_due(const struct proxy_request *request, uint64_t now)
{
    uint64_t deadline = request_deadline(request);
    return deadline && now >= deadline;
}

static bool branch_finished(struct branch *branch, int status, json_object *message)
{
    struct proxy_request *request = branch->owner;
    uint64_t now = trace_now().mono_ns;
    bool expired = request_due(request, now);
    if (branch->task) {
        struct proxy *proxy = request->proxy;
        proxy->stats.upstream_last_status[branch->route_index] = status;
        if (expired || branch->transport_fault) {
            circuit_cancel(&proxy->circuits[branch->route_index], &proxy->circuit_limits, branch->circuit_lease, now);
        } else if (proxy->circuit_limits.failures) {
            circuit_finish(&proxy->circuits[branch->route_index], &proxy->circuit_limits,
                           branch->circuit_lease, now, status >= 500 || !message);
        }
    }
    branch->task = NULL;
    if (branch->submitted_at) {
        request->upstream_us += (now - branch->submitted_at) / 1000;
        branch->submitted_at = 0;
    }
    return expired;
}

static void finish_branch(struct branch *branch, bool sse, const char *const *reasons)
{
    struct proxy_request *request = branch->owner;
    request->pending--;
    if (request->list && request->proxy->catalog_branches) {
        /* Retries, pages and approval are part of one route reservation. */
        struct proxy *proxy = request->proxy;
        release_route(branch);
        if (!request->reserved_routes && request->queued) {
            request->reserved = false;
            proxy->stats.active--;
        }
        wake_queue(proxy);
    }
    if (!request->connection) {
        return;
    }
    if (!request->list && branch->reason == NET_CIRCUIT_OPEN) {
        call_reply(request);
        return;
    }
    if (request->list && mcp_field(branch->response, "result", json_type_object) && !rewrite_catalog(branch, reasons)) {
        json_object_put(branch->response);
        branch->response = NULL;
        branch->status = 502;
    }
    if (!request->list && branch->response && security_mode(request->proxy->security) != SECURITY_OFF) {
        struct security *security = request->proxy->security;
        const char *name = branch->owner->selected_tool->public_name;
        json_object *body = mcp_field(branch->response, "result", json_type_object);
        if (!body) {
            body = mcp_field(branch->response, "error", json_type_object);
        }
        struct trace_clock started = trace_now();
        const char *reason = NULL;
        if (request->secure_result) {
            size_t length = 0;
            const char *encoded = json_object_to_json_string_length(branch->response, JSON_C_TO_STRING_PLAIN, &length);
            request->response.result_buffer_bytes = length;
            if (!encoded || length > SECURE_RESULT_MAX) {
                reason = "secure_result_limit";
            }
        }
        if (!reason) {
            reason = security_inspect(request->policy, SECURITY_OUTPUT, name, body);
        }
        bool continuation = request->mrtr_rule && !sse &&
            mrtr_input_required(branch->response, request->id, request->mrtr_forms, request->mrtr_url);
        if (!reason && continuation) {
            json_object *state = mcp_field(body, "requestState", json_type_string);
            json_object *args = mcp_field(mcp_field(request->call, "params", json_type_object), "arguments", json_type_object);
            json_object *public = request->snapshot == request->proxy->snapshot && !revocation_contains(&request->proxy->revoked, name) ?
                mrtr_issue(request->proxy->mrtr, request->mrtr_ticket, trace_now().mono_ns,
                           args, request->id, state, mcp_field(body, "inputRequests", json_type_object),
                           request->mrtr_round, request->mrtr_deadline) : NULL;
            if (public) {
                request->mrtr_ticket = NULL;
                json_object_put(branch->response);
                branch->response = public;
                body = mcp_field(public, "result", json_type_object);
            } else {
                reason = "mrtr_state_unavailable";
            }
        }
        if (!reason && security_mode(security) == SECURITY_FULL &&
            !continuation && !security_output_valid(branch->response, branch->definition)) {
            reason = "invalid_tool_output";
        }
        trace_policy(request->proxy, &request->trace, started, reason, request->routing->bindings[branch->route_index].server);
        if (reason) {
            audit_block(name, reason);
            json_object_put(branch->response);
            branch->response = security_error(request->id, reason);
            branch->status = 403;
        } else if (security_mode(security) == SECURITY_FULL) {
            json_object *envelope = json_object_new_object();
            json_object_object_add(envelope, "jsonrpc", json_object_new_string("2.0"));
            json_object_object_add(envelope, "id", json_object_get(request->id));
            bool result = mcp_field(branch->response, "result", json_type_object) != NULL;
            if (result) {
                security_mark_untrusted(body, name);
            }
            json_object_object_add(envelope, result ? "result" : "error", json_object_get(body));
            json_object_put(branch->response);
            branch->response = envelope;
        }
    }
    if (!branch->response) {
        fprintf(stderr, "upstream_tool=%s status=%d\n", request->selected_tool ? request->selected_tool->public_name :
                request->routing->bindings[branch->route_index].server, branch->status);
    }
    if (request->pending) {
        return;
    }

    struct branch *primary = &request->branches[0];
    if (!request->list) {
        request->sse = sse && (!request->secure_result || primary->status == 200);
        if (primary->status == 403 && security_mode(request->proxy->security) != SECURITY_OFF) {
            request->fault_blocked = request->fault_selected;
            call_reply(request);
            return;
        }
        if (!request->proxy->faults_stopped && !request->fault_selected) {
            request->fault_start = trace_now();
            request->fault_selected = fault_pick(request->faults, FAULT_RESPONSE,
                request->selected_tool->public_name, request->id, request->sequence,
                primary->response, &request->workflow, &request->fault);
        }
        if (!request->proxy->faults_stopped && request->fault_selected &&
            request->fault.point != FAULT_UPSTREAM_CONNECT && request->fault.point != FAULT_RESPONSE_HEADERS) {
            fault_reply(request);
        } else {
            call_reply(request);
        }
        return;
    }
    json_object *result = request->list && request->count > 1 ? merge_catalogs(request) : NULL;
    int reply_status = 200;
    if (!result) {
        result = json_object_get(primary->response);
        reply_status = primary->status;
    }
    if (!result) {
        const char *reason = reply_status == 504 ? "Upstream timeout" : "Invalid or unavailable upstream";
        result = mcp_error(request->id, -32603, reason, NULL);
    }
    if (request->proxy->revoked.count) {
        json_object *body = mcp_field(result, "result", json_type_object);
        json_object *tools = mcp_field(body, "tools", json_type_array);
        for (size_t i = tools ? json_object_array_length(tools) : 0; i > 0; i--) {
            const char *name = mcp_string(json_object_array_get_idx(tools, i - 1), "name", MCP_NAME_MAX);
            if (name && revocation_contains(&request->proxy->revoked, name)) {
                json_object_array_del_idx(tools, i - 1, 1);
                json_object_object_add(body, "ttlMs", json_object_new_int(0));
                json_object_object_add(body, "cacheScope", json_object_new_string("private"));
            }
        }
    }
    if (reply_status == 200 && request->proxy->catalog_cursors) {
        json_object *page = request->snapshot == request->proxy->snapshot ?
            catalog_first_page(request->proxy->catalog_cursors, result, request->id, request->trace.principal,
                               trace_now().mono_ns) : NULL;
        json_object_put(result);
        result = page;
        if (!result) {
            reply_status = 503;
            result = mcp_error(request->id, -32603, "Catalog cursor unavailable", NULL);
        }
    }
    request->state = DRAINING;
    if (reply_status >= 500) {
        net_response_reason(&request->proxy->stats, request->http, primary->reason);
    }
    send_traced_json(request, reply_status, result);
}

static bool approval_ready(struct branch *branch)
{
    struct proxy_request *request = branch->owner;
    branch->approval = NULL;
    enum request_callback_action action = request_callback_check(request->state, request->connection != NULL,
                                                                 trace_now().mono_ns, request_deadline(request), false);
    if (action == REQUEST_CALLBACK_EXPIRE) {
        expire_request(-1, 0, request);
    }
    return action == REQUEST_CALLBACK_RUN;
}

static void catalog_checked(void *context, const char *const *reasons)
{
    struct branch *branch = context;
    if (approval_ready(branch)) {
        finish_branch(branch, false, reasons);
    }
}

static bool schedule_catalog_retry(struct branch *branch, int status);
static void submit_branch(struct branch *branch, const char *method, const char *name, json_object *body,
                          struct upstream_handlers handlers);

enum catalog_page_result { CATALOG_READY, CATALOG_CONTINUE, CATALOG_INVALID };

static json_object *preflight_meta(void)
{
    json_object *meta = json_object_new_object();
    json_object *client = json_object_new_object();
    if (!meta || !client) {
        json_object_put(meta);
        json_object_put(client);
        return NULL;
    }
    json_object_object_add(client, "name", json_object_new_string("mcpguard"));
    json_object_object_add(client, "version", json_object_new_string("2.1"));
    json_object_object_add(meta, MCP_META_VERSION, json_object_new_string(MCP_VERSION));
    json_object_object_add(meta, MCP_META_CAPS, json_object_new_object());
    json_object_object_add(meta, "io.modelcontextprotocol/clientInfo", client);
    return meta;
}

static enum catalog_page_result catalog_page(struct branch *branch, json_object **message, json_object **next)
{
    struct proxy_request *request = branch->owner;
    struct catalog_pages *pages = branch->pages;
    if (request->proxy->catalog_pages <= 1 || request->routing->legacy_upstream[branch->route_index]) {
        return CATALOG_READY;
    }
    const struct route_binding *binding = &request->routing->bindings[branch->route_index];
    json_object *result = mcp_field(*message, "result", json_type_object);
    json_object *cursor = NULL;
    bool has_cursor = json_object_object_get_ex(result, "nextCursor", &cursor);
    if (!pages && !has_cursor) {
        return CATALOG_READY;
    }
    if (cursor && (!json_object_is_type(cursor, json_type_string) ||
                   (size_t)json_object_get_string_len(cursor) > CATALOG_CURSOR_MAX)) {
        return CATALOG_INVALID;
    }
    if (!pages && !cursor) {
        json_object_object_del(result, "nextCursor");
        return CATALOG_READY;
    }
    json_object *tools = mcp_field(result, "tools", json_type_array);
    json_object *assembled = pages ? mcp_field(mcp_field(pages->first, "result", json_type_object), "tools", json_type_array) : NULL;
    size_t count = assembled ? json_object_array_length(assembled) : 0;
    if (!tools || count + json_object_array_length(tools) > binding->tool_count) {
        return CATALOG_INVALID;
    }
    if (!pages) {
        branch->pages = pages = calloc(1, sizeof(*pages));
        if (!pages) {
            return CATALOG_INVALID;
        }
        pages->first = json_object_get(*message);
        pages->expires_ns = UINT64_MAX;
        pages->public = true;
    } else {
        for (size_t i = 0; i < json_object_array_length(tools); i++) {
            json_object *item = json_object_get(json_object_array_get_idx(tools, i));
            if (json_object_array_add(assembled, item) != 0) {
                json_object_put(item);
                return CATALOG_INVALID;
            }
        }
    }
    const char *scope = mcp_string(result, "cacheScope", 16);
    int64_t ttl = json_object_get_int64(mcp_field(result, "ttlMs", json_type_int));
    uint64_t now = trace_now().mono_ns;
    uint64_t expires = catalog_expiry(ttl, now);
    if (expires < pages->expires_ns) {
        pages->expires_ns = expires;
    }
    pages->public = pages->public && scope && !strcmp(scope, "public");
    json_object_get(cursor);
    json_object_object_del(result, "nextCursor");
    json_object *found[MCP_UPSTREAM_TOOLS_MAX] = {0};
    if (!catalog_entries(binding, pages->first, found)) {
        json_object_put(cursor);
        return CATALOG_INVALID;
    }
    if (cursor) {
        if (pages->continued + 1 >= request->proxy->catalog_pages) {
            json_object_put(cursor);
            return CATALOG_INVALID;
        }
        for (size_t i = 0; i < pages->continued; i++) {
            if (json_object_equal(pages->seen[i], cursor)) {
                json_object_put(cursor);
                return CATALOG_INVALID;
            }
        }
        pages->seen[pages->continued++] = cursor;
        json_object *meta = NULL;
        json_object *request_meta = mcp_field(mcp_field(request->call, "params", json_type_object), "_meta", json_type_object);
        if (request->list && request_meta) {
            json_object_deep_copy(request_meta, &meta, NULL);
        } else if (!request->list) {
            meta = preflight_meta();
        }
        json_object *params = json_object_new_object();
        *next = json_object_new_object();
        if (!params || !*next || !meta) {
            json_object_put(meta);
            json_object_put(params);
            json_object_put(*next);
            *next = NULL;
            return CATALOG_INVALID;
        }
        char page_id[32];
        snprintf(page_id, sizeof(page_id), "mcpguard-page-%zu", pages->continued + 1);
        const char *original = json_object_is_type(request->id, json_type_string) ? json_object_get_string(request->id) : NULL;
        if (original && !strcmp(original, page_id)) {
            strcat(page_id, "-next");
        }
        json_object_object_add(*next, "jsonrpc", json_object_new_string("2.0"));
        json_object_object_add(*next, "id", json_object_new_string(page_id));
        json_object_object_add(*next, "method", json_object_new_string("tools/list"));
        json_object_object_add(*next, "params", params);
        json_object_object_add(params, "_meta", meta);
        json_object_object_add(params, "cursor", json_object_get(cursor));
        return CATALOG_CONTINUE;
    }
    json_object *merged = mcp_field(pages->first, "result", json_type_object);
    json_object_object_add(merged, "ttlMs", json_object_new_uint64(pages->expires_ns > now ? (pages->expires_ns - now) / 1000000 : 0));
    json_object_object_add(merged, "cacheScope", json_object_new_string(pages->public ? "public" : "private"));
    json_object_put(*message);
    *message = json_object_get(pages->first);
    return CATALOG_READY;
}

static void branch_done(void *context, int status, json_object *message, bool sse)
{
    struct branch *branch = context;
    struct proxy_request *request = branch->owner;
    struct proxy *proxy = request->proxy;
    if (branch->task && request->business_submitted && message && status < 500) {
        request->business_response = true;
        json_object *result = mcp_field(message, "result", json_type_object);
        request->business_success = status == 200 && result &&
            !json_object_get_boolean(mcp_field(result, "isError", json_type_boolean)) &&
            !json_object_object_get_ex(result, "requestState", NULL);
    }
    bool network_attempt = branch->task != NULL;
    if (branch_finished(branch, status, message)) {
        json_object_put(message);
        expire_request(-1, 0, request);
        return;
    }
    /* A close can precede this callback while deferred cleanup still owns
     * the request. The completed task is detached above. Never start a page. */
    if (request->list && (!request->connection || request->state != FORWARDING)) {
        json_object_put(message);
        return;
    }
    if (request->list && status == 200 && !branch->from_cache) {
        json_object *next = NULL;
        enum catalog_page_result page = catalog_page(branch, &message, &next);
        if (page == CATALOG_CONTINUE) {
            json_object_put(message);
            submit_branch(branch, "tools/list", NULL, next, (struct upstream_handlers){.done = branch_done});
            json_object_put(next);
            return;
        }
        if (page == CATALOG_INVALID) {
            json_object_put(message);
            message = NULL;
            status = 502;
        }
    }
    if (request->list && !branch->pages && network_attempt && schedule_catalog_retry(branch, status)) {
        json_object_put(message);
        return;
    }
    branch->status = status;
    if (branch->transport_fault) {
        request->fault_applied = true;
        if (request->fault.point == FAULT_UPSTREAM_CONNECT) {
            request->business_submitted = false;
        }
        if (status == 503) {
            branch->reason = NET_FAULT_503;
        }
    }
    if (branch->reason == NET_OK) {
        if (status == 503) {
            branch->reason = NET_UPSTREAM_503;
        } else if (status == 504) {
            branch->reason = NET_UPSTREAM_TIMEOUT;
        } else if (!message) {
            branch->reason = NET_UPSTREAM_FAILURE;
        }
    }
    branch->response = message;
    const char *reasons[MCP_UPSTREAM_TOOLS_MAX] = {0};
    if (request->connection && request->list && mcp_field(message, "result", json_type_object)) {
        const struct route_binding *binding = &request->routing->bindings[branch->route_index];
        if (!catalog_entries(binding, message, branch->catalog_tools)) {
            json_object_put(branch->response);
            branch->response = NULL;
            branch->status = 502;
        } else {
            enum security_mode mode = security_mode(proxy->security);
            branch->inspection_started = trace_now();
            if (mode != SECURITY_OFF) {
                for (size_t i = 0; i < binding->tool_count; i++) {
                    branch->rule_reasons[i] = assess_definition(branch, binding->tools[i].public_name, branch->catalog_tools[i]);
                }
            }
            if (mode == SECURITY_FULL) {
                struct security_pin pins[MCP_UPSTREAM_TOOLS_MAX] = {0};
                for (size_t i = 0; i < binding->tool_count; i++) {
                    if (!security_pin_prepare(&pins[i], proxy->security, request->routing, branch->route_index,
                            binding->tools[i].public_name, branch->catalog_tools[i],
                            !branch->rule_reasons[i] && security_first_enroll(proxy->security)) &&
                        !branch->rule_reasons[i]) {
                        branch->rule_reasons[i] = "fingerprint_failed";
                    }
                }
                branch->approval = approval_submit(proxy->approvals, pins, binding->tool_count,
                                                    catalog_checked, branch);
                if (branch->approval) {
                    return;
                }
                for (size_t i = 0; i < binding->tool_count; i++) {
                    reasons[i] = "baseline_unavailable";
                }
            }
        }
    }
    finish_branch(branch, sse, reasons);
}

static const char *write_gate(const struct proxy *proxy, const struct route_tool *tool,
                              const struct route_snapshot *snapshot, uint64_t now)
{
    if (!proxy->write_owner || tool->effect == TOOL_READ_ONLY) {
        return NULL;
    }
    if (!route_effect_requires_full(tool->effect)) {
        return "write_effect_unclassified";
    }
    if (strcmp(proxy->write_owner, proxy->instance_id)) {
        return "write_owner_mismatch";
    }
    return snapshot != proxy->snapshot || now >= proxy->write_lease_until ? "write_lease_unavailable" : NULL;
}

static void submit_branch(struct branch *branch, const char *method, const char *name, json_object *body,
                          struct upstream_handlers handlers)
{
    struct proxy_request *request = branch->owner;
    struct proxy *proxy = request->proxy;
    size_t index = branch->route_index;
    struct circuit *circuit = &proxy->circuits[index];
    uint64_t now = trace_now().mono_ns;
    if (!strcmp(method, "tools/call")) {
        const char *blocked = write_gate(proxy, request->selected_tool, request->snapshot, now);
        if (blocked) {
            request->state = DRAINING;
            audit_block(request->selected_tool->public_name, blocked);
            send_traced_json(request, 503, local_rejection(request, blocked));
            return;
        }
        if (request->mrtr_round && (now >= request->mrtr_expires || request->snapshot != proxy->snapshot ||
            revocation_contains(&proxy->revoked, request->selected_tool->public_name))) {
            handlers.done(branch, 403, local_rejection(request, "mrtr_state_unavailable"), false);
            return;
        }
        handlers.allow_state_continuation = request->mrtr_rule != NULL;
        handlers.isolate_business_connection = request->selected_tool->effect != TOOL_READ_ONLY;
        handlers.allow_form_continuation = request->mrtr_forms;
        handlers.approved_continuation_url = request->mrtr_url;
    }
    if (request_due(request, now)) {
        expire_request(-1, 0, request);
        return;
    }
    if (handlers.allow_state_continuation) {
        request->mrtr_ticket = mrtr_reserve(proxy->mrtr, request->mrtr_rule, now, request->mrtr_actor);
        if (!request->mrtr_ticket) {
            handlers.done(branch, 403, local_rejection(request, "mrtr_state_unavailable"), false);
            return;
        }
    }
    if (!circuit_try(circuit, now, &branch->circuit_lease)) {
        branch->reason = NET_CIRCUIT_OPEN;
        branch_done(branch, 503, mcp_error(request->id, -32603, "Upstream circuit open", NULL), false);
        return;
    }
    struct transport_fault fault = {0};
    if (request->fault_selected && !proxy->faults_stopped && !strcmp(method, "tools/call")) {
        if (request->fault.point == FAULT_UPSTREAM_CONNECT) {
            fault.point = TRANSPORT_FAULT_CONNECT;
        } else if (request->fault.point == FAULT_RESPONSE_HEADERS) {
            fault.point = TRANSPORT_FAULT_HEADERS;
        }
        fault.status = (int)request->fault.value;
        fault.applied = &branch->transport_fault;
        fault.stopped = &proxy->faults_stopped;
    }
    branch->submitted_at = now;
    json_object *upstream_id = NULL;
    json_object_object_get_ex(body, "id", &upstream_id);
    branch->task = upstream_submit(proxy->pool, request->routing->ports[index], method, name, body,
                                   upstream_id, handlers, branch, &request->trace,
                                   &request->routing->bindings[index], request->routing->legacy_upstream[index],
                                   request->routing->https_upstream[index], request->expires, fault);
    if (!branch->task) {
        circuit_cancel(circuit, &proxy->circuit_limits, branch->circuit_lease, now);
        branch->reason = NET_INTERNAL;
        handlers.done(branch, 502, NULL, false);
    } else if (branch->retry_timer && !branch->pages) {
        branch->retries++;
        proxy->stats.retries++;
    } else if (!strcmp(method, "tools/call")) {
        request->business_submitted = true;
    }
}
static void retry_catalog(evutil_socket_t fd, short events, void *context)
{
    (void)fd;
    (void)events;
    struct branch *branch = context;
    struct proxy_request *request = branch->owner;
    if (!request->connection || request->state != FORWARDING) {
        return;
    }
    struct upstream_handlers handlers = {.done = branch_done};
    submit_branch(branch, "tools/list", NULL, request->call, handlers);
}

static bool schedule_catalog_retry(struct branch *branch, int status)
{
    struct proxy_request *request = branch->owner;
    struct proxy *proxy = request->proxy;
    if (!request->connection || branch->retries >= proxy->catalog_retries || (status != 502 && status != 503 &&
        status != 504) || proxy->circuits[branch->route_index].state != CIRCUIT_CLOSED) {
        return false;
    }
    uint64_t now = trace_now().mono_ns;
    unsigned base_ms = 40U << branch->retries;
    unsigned delay = base_ms + (unsigned)(now % base_ms);
    if (request->expires && now + (uint64_t)delay * 1000000 >= request->expires) {
        return false;
    }
    if (!branch->retry_timer) {
        branch->retry_timer = evtimer_new(proxy->base, retry_catalog, branch);
    }
    struct timeval wait = {0, (long)delay * 1000};
    return branch->retry_timer && evtimer_add(branch->retry_timer, &wait) == 0;
}
static bool operation_digest(const char *const *parts, size_t count, char output[TOOL_DIGEST_SIZE])
{
    json_object *values = json_object_new_array_ext((int)count);
    bool ok = values != NULL;
    for (size_t i = 0; ok && i < count; i++) {
        json_object *part = json_object_new_string(parts[i]);
        ok = part && json_object_array_add(values, part) == 0;
        if (!ok) {
            json_object_put(part);
        }
    }
    ok = ok && tool_digest(values, output);
    json_object_put(values);
    return ok;
}

static bool prepare_operation(struct branch *branch, json_object *args, const char *id)
{
    struct proxy_request *request = branch->owner;
    const struct security_principal *principal = request->trace.principal;
    if (!principal || !branch->approved_digest[0]) {
        return false;
    }
    const char *key[] = {"mcpguard-operation-key-v1", principal->tenant, principal->id,
                         request->selected_tool->public_name, id};
    char argument_digest[TOOL_DIGEST_SIZE], credential[32];
    snprintf(credential, sizeof(credential), "%" PRIu64, principal->credential_generation);
    const char *scope[] = {"mcpguard-operation-scope-v1", request->operation.key, branch->approved_digest,
                           argument_digest, principal->generation, credential, request->routing->version};
    request->operation.state = OPERATION_PERMITTED;
    return operation_digest(key, sizeof(key) / sizeof(key[0]), request->operation.key) &&
        tool_digest(args, argument_digest) &&
        operation_digest(scope, sizeof(scope) / sizeof(scope[0]), request->operation.scope);
}

static void dispatch_approved_call(struct branch *branch, const struct mcp_param_headers *headers)
{
    struct proxy_request *request = branch->owner;
    const struct route_tool *selected = request->selected_tool;
    fprintf(stderr, "security=ALLOW tool=%s reason=approved_definition\n", selected->public_name);
    struct upstream_handlers handlers = {
        .done = branch_done, .stream = forward_notification, .ready = stream_ready, .parameters = headers
    };
    submit_branch(branch, "tools/call", selected->upstream_name, request->call, handlers);
}

static void operation_recorded(void *context, const char *const *reasons)
{
    struct branch *branch = context;
    struct proxy_request *request = branch->owner;
    request->operation_fenced = !reasons[0];
    if (!approval_ready(branch)) {
        return;
    }
    if (request->operation_fenced) {
        dispatch_approved_call(branch, NULL);
        return;
    }
    int status = !strcmp(reasons[0], "operation_already_recorded") || !strcmp(reasons[0], "operation_scope_conflict") ?
        409 : 503;
    request->state = DRAINING;
    send_traced_json(request, status, local_rejection(request, reasons[0]));
}

static void finish_call_check(struct branch *branch, const char *reason)
{
    struct proxy_request *request = branch->owner;
    size_t index = branch->route_index;
    const struct route_tool *selected = request->selected_tool;
    json_object *tool = branch->definition;
    if (!tool && !reason) {
        reason = "tool_removed";
    }
    json_object *params = mcp_field(request->call, "params", json_type_object);
    json_object *args = mcp_field(params, "arguments", json_type_object);
    if (!args) {
        args = json_object_new_object();
        json_object_object_add(params, "arguments", args);
    }
    if (!reason && !security_schema_matches(mcp_field(tool, "inputSchema", json_type_object), args)) {
        reason = "invalid_tool_arguments";
    }
    const struct sink_rule *sink = security_sink_rule(request->policy, selected->public_name);
    if (!reason && sink) {
        struct trace_clock started = trace_now();
        if (!security_sink_authorized(sink, args)) {
            reason = "sink_scope_denied";
        }
        struct trace span = trace_child(&request->trace, started);
        trace_finish(&span, "mcp.security.sink", 1, (struct trace_details){
            .operation = sink->operation, .destination = sink->destination, .data_scope = sink->data_scope,
            .client_id = getenv("MCPGUARD_CLIENT_ID"), .tenant_id = getenv("MCPGUARD_TENANT_ID"),
            .decision = reason ? "DENY" : "ALLOW", .reason = reason, .failed = reason != NULL});
    }
    trace_policy(request->proxy, &request->trace, branch->inspection_started, reason, request->routing->bindings[index].server);
    if (reason) {
        audit_block(selected->public_name, reason);
        request->state = DRAINING;
        request->fault_blocked = request->fault_selected;
        send_traced_json(request, 403, security_error(request->id, reason));
        return;
    }
    bool ledger = route_effect_requires_full(selected->effect) && security_operations_enabled(request->proxy->security);
    if (ledger) {
        json_object *meta = mcp_field(params, "_meta", json_type_object);
        const char *id = mcp_string(meta, "io.mcpguard/operationId", 64);
        if (!id || !*id || strspn(id, "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-") != strlen(id)) {
            request->state = DRAINING;
            send_traced_json(request, 400, mcp_error(request->id, -32602, "A valid operation ID is required", NULL));
        } else if (request->mrtr_rule || mirror_parameters(branch, selected->public_name)) {
            request->state = DRAINING;
            send_traced_json(request, 403, local_rejection(request, "operation_combination_unsupported"));
        } else if (!prepare_operation(branch, args, id) ||
            !(branch->approval = approval_submit_operation(request->proxy->approvals, &request->operation,
                                                            operation_recorded, branch))) {
            request->state = DRAINING;
            send_traced_json(request, 503, local_rejection(request, "operation_ledger_unavailable"));
        }
        return;
    }
    struct mcp_param_headers headers;
    const struct mcp_param_headers *mirror = NULL;
    if (mirror_parameters(branch, selected->public_name)) {
        if (!mcp_param_collect(mcp_field(tool, "inputSchema", json_type_object), args, &headers) ||
            !mcp_param_match(&headers, evhttp_request_get_input_headers(request->http))) {
            audit_block(selected->public_name, "parameter_header_mismatch");
            request->state = DRAINING;
            request->fault_blocked = request->fault_selected;
            send_traced_json(request, 400, mcp_error(request->id, -32020, "Header mismatch", NULL));
            return;
        }
        mirror = &headers;
    }
    dispatch_approved_call(branch, mirror);
}
static void call_pin_checked(void *context, const char *const *reasons)
{
    struct branch *branch = context;
    if (approval_ready(branch)) {
        finish_call_check(branch, branch->rule_reasons[0] ? branch->rule_reasons[0] : reasons[0]);
    }
}

static void call_checked(void *context, int status, json_object *message, bool sse)
{
    (void)sse;
    struct branch *branch = context;
    struct proxy_request *request = branch->owner;
    struct proxy *proxy = request->proxy;
    size_t index = branch->route_index;
    if (branch_finished(branch, status, message)) {
        json_object_put(message);
        expire_request(-1, 0, request);
        return;
    }
    if (!request->connection) {
        json_object_put(message);
        return;
    }
    const struct route_binding *binding = &request->routing->bindings[index];
    const struct route_tool *selected = request->selected_tool;
    if (status == 200) {
        json_object *next = NULL;
        enum catalog_page_result page = catalog_page(branch, &message, &next);
        if (page == CATALOG_CONTINUE) {
            json_object_put(message);
            submit_branch(branch, "tools/list", NULL, next, (struct upstream_handlers){.done = call_checked});
            json_object_put(next);
            return;
        }
        if (page == CATALOG_INVALID) {
            status = 502;
        }
    }
    json_object *found[MCP_UPSTREAM_TOOLS_MAX] = {0};
    if (status != 200 || !catalog_entries(binding, message, found)) {
        json_object_put(message);
        audit_block(selected->public_name, "catalog_unavailable");
        if (status == 503) {
            branch->reason = NET_UPSTREAM_503;
        }
        branch_done(branch, status == 504 ? 504 : 502, NULL, false);
        return;
    }
    json_object *tool = found[(size_t)(selected - binding->tools)];
    branch->definition = json_object_get(tool);
    json_object_put(message);
    branch->inspection_started = trace_now();
    struct security_pin pin = {0};
    const char *reason = assess_definition(branch, selected->public_name, tool);
    bool fingerprinted = security_pin_prepare(&pin, proxy->security, request->routing, index, selected->public_name, tool,
                                               !reason && security_first_enroll(proxy->security));
    if (fingerprinted) {
        memcpy(branch->approved_digest, pin.digest, sizeof(branch->approved_digest));
    }
    branch->rule_reasons[0] = !reason && !fingerprinted ? "fingerprint_failed" : reason;
    branch->approval = approval_submit(proxy->approvals, &pin, 1, call_pin_checked, branch);
    if (!branch->approval) {
        finish_call_check(branch, branch->rule_reasons[0] ? branch->rule_reasons[0] : "baseline_unavailable");
    }
}

static void check_call_catalog(struct branch *branch)
{
    struct proxy_request *request = branch->owner;
    json_object *probe = json_object_new_object();
    json_object *params = json_object_new_object();
    json_object *meta = preflight_meta();
    if (!probe || !params || !meta) {
        json_object_put(probe);
        json_object_put(params);
        json_object_put(meta);
        branch_done(branch, 502, NULL, false);
        return;
    }
    json_object_object_add(probe, "jsonrpc", json_object_new_string("2.0"));
    json_object_object_add(probe, "id", json_object_get(request->id));
    json_object_object_add(probe, "method", json_object_new_string("tools/list"));
    json_object_object_add(probe, "params", params);
    json_object_object_add(params, "_meta", meta);
    struct upstream_handlers handlers = {.done = call_checked};
    submit_branch(branch, "tools/list", NULL, probe, handlers);
    json_object_put(probe);
}
static bool arm_timeout(struct proxy_request *request)
{
    uint64_t at = request_deadline(request);
    if (!at) {
        return !request->deadline_timer || event_del(request->deadline_timer) == 0;
    }
    if (!request->deadline_timer) {
        return false;
    }
    uint64_t now = trace_now().mono_ns;
    uint64_t us = at > now ? (at - now + 999) / 1000 : 0;
    struct timeval delay = {.tv_sec = (long)(us / 1000000), .tv_usec = (long)(us % 1000000)};
    return evtimer_add(request->deadline_timer, &delay) == 0;
}

static void stop_work(struct proxy_request *r)
{
    remove_waiter(r);
    wake_queue(r->proxy);
    if (r->fault_timer) {
        event_del(r->fault_timer);
    }
    for (unsigned i = 0; i < r->count; i++) {
        approval_cancel(r->branches[i].approval);
        r->branches[i].approval = NULL;
        cancel_branch(&r->branches[i]);
    }
}

void proxy_revoke(struct proxy *proxy, const struct revocations *revoked)
{
    proxy->write_lease_until = 0;
    catalog_cursors_clear(proxy->catalog_cursors);
    mrtr_clear(proxy->mrtr);
    proxy->revoked = *revoked;
    subscriptions_changed(proxy->subscriptions, true);
    struct proxy_request *request = proxy->active;
    while (request) {
        struct proxy_request *next = request->next;
        if (request->connection && request->selected_tool &&
            revocation_contains(revoked, request->selected_tool->public_name)) {
            if (request->state == STREAMING || request->state == DRAINING || request->state == FAILED) {
                evhttp_connection_free(request->connection);
            } else {
                stop_work(request);
                request->state = DRAINING;
                send_traced_json(request, 403, local_rejection(request, "tool_revoked"));
            }
        }
        request = next;
    }
}
static void expire_request(evutil_socket_t fd, short events, void *context)
{
    (void)fd;
    (void)events;
    struct proxy_request *r = context;
    if (!r->connection || r->state == DRAINING || r->state == FAILED) {
        return;
    }
    uint64_t now = trace_now().mono_ns;
    bool deadline = r->expires && now >= r->expires;
    if (!deadline && (!r->queued || now < r->queue_expires)) {
        arm_timeout(r);
        return;
    }
    enum net_reason reason = deadline ? NET_DEADLINE : NET_QUEUE_TIMEOUT;
    int status = deadline ? 504 : 503;
    if (r->state == STREAMING) {
        r->state = FAILED;
        r->proxy->stats.reasons[reason]++;
        evhttp_connection_free(r->connection);
        return;
    }
    stop_work(r);
    r->state = DRAINING;
    net_response_reason(&r->proxy->stats, r->http, reason);
    send_traced_json(r, status, mcp_error(r->id, -32603,
        deadline ? "Gateway request deadline exceeded" : "Gateway queue wait exceeded", NULL));
}

static enum net_reason admission_pressure(const struct proxy *proxy, unsigned mask)
{
    if (proxy->stats.active >= proxy->max_active) {
        return NET_GLOBAL_LIMIT;
    }
    for (unsigned i = 0; i < MCP_UPSTREAMS_MAX; i++) {
        if ((mask & (1U << i)) && proxy->reserved[i] >= proxy->upstream_limit[i]) {
            return NET_UPSTREAM_LIMIT;
        }
    }
    return NET_OK;
}

static enum net_reason principal_admission(const struct proxy *proxy, const struct security_principal *principal)
{
    if (!principal || (!principal->max_outstanding && !principal->tenant_max_outstanding)) {
        return NET_OK;
    }
    unsigned principal_outstanding = 0, tenant_outstanding = 0;
    for (const struct proxy_request *request = proxy->active; request; request = request->next) {
        const struct security_principal *owner = request->trace.principal;
        if (owner && !strcmp(owner->tenant, principal->tenant)) {
            tenant_outstanding++;
            principal_outstanding += !strcmp(owner->id, principal->id);
        }
    }
    if (principal->max_outstanding && principal_outstanding >= principal->max_outstanding) {
        return NET_PRINCIPAL_LIMIT;
    }
    return principal->tenant_max_outstanding && tenant_outstanding >= principal->tenant_max_outstanding ?
        NET_TENANT_LIMIT : NET_OK;
}

static void revalidate_authorization(struct proxy *proxy, const struct principal_store *principals)
{
    subscriptions_revalidate(proxy->subscriptions, principals);
    struct proxy_request *request = proxy->active;
    while (request) {
        struct proxy_request *next = request->next;
        if (request->connection && request->trace.principal &&
            !security_principal_preserved(principals, request->trace.principal)) {
            if (request->response.response_commit || request->state == STREAMING ||
                request->state == DRAINING || request->state == FAILED) {
                evhttp_connection_free(request->connection);
            } else {
                stop_work(request);
                request->state = DRAINING;
                trace_policy(proxy, &request->trace, trace_now(), "principal_authorization_revoked", NULL);
                send_traced_json(request, 403, security_error(request->id, "principal_authorization_revoked"));
            }
        }
        request = next;
    }
}

static void forward_admitted(struct proxy_request *request, unsigned ready)
{
    struct proxy *proxy = request->proxy;
    json_object *root = request->call;
    bool list = request->list;
    const struct route_tool *selected = request->selected_tool;
    enum security_mode mode = security_mode(proxy->security);
    const char *method = list ? "tools/list" : "tools/call";
    json_object *params = mcp_field(root, "params", json_type_object);
    request->state = FORWARDING;
    if (!list) {
        fault_workflow_read(&request->workflow, params);
        request->sequence = fault_sequence(proxy->faults);
        request->fault_start = trace_now();
        request->fault_selected = !proxy->faults_stopped && fault_pick(request->faults, FAULT_REQUEST,
            selected->public_name, request->id, request->sequence, root, &request->workflow, &request->fault);
        if (request->fault_selected && request->fault.point == FAULT_PRE_REQUEST) {
            fault_reply(request);
            return;
        }
    }
    const char *name = selected ? selected->upstream_name : NULL;
    if (name) {
        json_object_object_add(params, "name", json_object_new_string(name));
    }
    if (!list && mode == SECURITY_FULL) {
        check_call_catalog(&request->branches[0]);
        return;
    }
    struct upstream_handlers handlers = {.done = branch_done};
    if (!list) {
        handlers.ready = stream_ready;
        handlers.stream = forward_notification;
    }
    for (unsigned i = 0; i < request->count && request->state == FORWARDING; i++) {
        struct branch *branch = &request->branches[i];
        if (!(ready & (1U << branch->route_index))) {
            continue;
        }
        json_object *cached = list ? cached_catalog(branch) : NULL;
        if (cached) {
            branch_done(branch, 200, cached, false);
            continue;
        }
        submit_branch(branch, method, name, root, handlers);
    }
}
static void admit_request(struct proxy_request *request, unsigned ready)
{
    struct proxy *p = request->proxy;
    uint64_t now = trace_now().mono_ns;
    if (request_due(request, now)) {
        expire_request(-1, 0, request);
        return;
    }
    if (ready == request->route_mask) {
        remove_waiter(request);
        request->queue_expires = 0;
    }
    if (!arm_timeout(request)) {
        stop_work(request);
        request->state = DRAINING;
        net_response_reason(&p->stats, request->http, NET_INTERNAL);
        send_traced_json(request, 500, mcp_error(request->id, -32603, "Gateway timer unavailable", NULL));
        return;
    }
    if (!request->count) {
        for (size_t i = 0; i < MCP_UPSTREAMS_MAX; i++) {
            if (request->route_mask & (1U << i)) {
                request->branches[request->count++] = (struct branch){.owner = request, .route_index = i};
            }
        }
        request->pending = request->count;
        p->stats.admitted++;
    }
    if (!request->reserved) {
        request->reserved = true;
        if (++p->stats.active > p->stats.peak_active) {
            p->stats.peak_active = p->stats.active;
        }
    }
    request->route_mask &= ~ready;
    request->reserved_routes |= ready;
    for (unsigned i = 0; i < request->count; i++) {
        struct branch *branch = &request->branches[i];
        size_t route = branch->route_index;
        if (ready & (1U << route)) {
            p->reserved[route]++;
            if (p->single_refresh && request->list && catalog_cache_enabled(request, route)) {
                p->refreshing_routes |= 1U << route;
            }
            branch->reserved_at = now;
            if (p->expose_metrics) {
                p->stats.slot_acquisitions[route]++;
                if (p->reserved[route] > p->stats.slot_peak[route]) {
                    p->stats.slot_peak[route] = p->reserved[route];
                }
            }
        }
    }
    forward_admitted(request, ready);
}

/* Only a current-generation listing waits for a refresh. Calls can use spare slots. */
static unsigned competing_routes(const struct proxy *proxy, const struct proxy_request *request)
{
    return request->list && request->routing == proxy->routing ?
        request->route_mask & ~proxy->refreshing_routes : request->route_mask;
}

/* A blocked listing keeps its last free slot on each other route. Only
 * ordinary calls may borrow the surplus while it waits for a busy route. */
static unsigned call_barrier(const struct proxy *proxy, const struct proxy_request *request, unsigned routes)
{
    if (!proxy->adaptive_branches || !request->list || request->routing != proxy->routing) {
        return routes;
    }
    unsigned spare = 0;
    bool blocked = false;
    for (unsigned i = 0; i < MCP_UPSTREAMS_MAX; i++) {
        if (routes & (1U << i)) {
            if (proxy->reserved[i] >= proxy->upstream_limit[i]) {
                blocked = true;
            } else if (proxy->reserved[i] + 1 < proxy->upstream_limit[i]) {
                spare |= 1U << i;
            }
        }
    }
    return blocked ? routes & ~spare : routes;
}

static bool can_start_partial(const struct proxy_request *request, unsigned ready, uint64_t now)
{
    const struct proxy *p = request->proxy;
    if (request->routing != p->routing || p->stats.active + (request->reserved ? 0U : 1U) >= p->max_active) {
        return false;
    }
    uint64_t wait = 0, cost = 0;
    for (unsigned i = 0; i < MCP_UPSTREAMS_MAX; i++) {
        unsigned bit = 1U << i;
        if (!(request->route_mask & bit)) {
            continue;
        }
        if (!p->last_catalog_ns[i]) {
            return false;
        }
        if (p->last_catalog_ns[i] > cost) {
            cost = p->last_catalog_ns[i];
        }
        if (ready & bit) {
            if (p->reserved[i] + 1 >= p->upstream_limit[i]) {
                return false;
            }
        } else {
            if (!p->last_call_ns[i]) {
                return false;
            }
            if (p->last_call_ns[i] > wait) {
                wait = p->last_call_ns[i];
            }
        }
    }
    /* Queued requests have a live timeout, checked on this same clock tick. */
    uint64_t budget = request_deadline(request) - now;
    return wait < budget && cost < budget - wait;
}

static struct proxy_request *select_waiter(struct proxy *proxy, uint64_t now, unsigned *ready)
{
    unsigned earlier_routes = 0, earlier_calls = 0;
    for (struct proxy_request *request = proxy->queued_head; request; request = request->queue_next) {
        if (!request->connection || request_due(request, now)) {
            return request;
        }
        if (request->list && proxy->catalog_branches) {
            if (request->reserved || proxy->stats.active < proxy->max_active) {
                *ready = competing_routes(proxy, request) & ~earlier_routes;
                for (unsigned i = 0; i < MCP_UPSTREAMS_MAX; i++) {
                    if (proxy->reserved[i] >= proxy->upstream_limit[i]) {
                        *ready &= ~(1U << i);
                    }
                }
                if (*ready && (!proxy->adaptive_branches || *ready == request->route_mask ||
                               (!(earlier_routes & request->route_mask) && can_start_partial(request, *ready, now)))) {
                    return request;
                }
            }
        } else {
            enum net_reason pressure = admission_pressure(proxy, request->route_mask);
            if (pressure == NET_OK && !(earlier_calls & request->route_mask)) {
                *ready = request->route_mask;
                return request;
            }
            if (!proxy->queue_disjoint || (pressure == NET_GLOBAL_LIMIT && !proxy->catalog_branches)) {
                return NULL;
            }
        }
        unsigned routes = competing_routes(proxy, request);
        earlier_routes |= routes;
        earlier_calls |= call_barrier(proxy, request, routes);
    }
    return NULL;
}

static bool disjoint_arrival(const struct proxy *proxy, unsigned mask, bool list)
{
    if (!proxy->queue_disjoint || !proxy->queued_head) {
        return false;
    }
    for (const struct proxy_request *request = proxy->queued_head; request; request = request->queue_next) {
        unsigned routes = competing_routes(proxy, request);
        if (!list) {
            routes = call_barrier(proxy, request, routes);
        }
        if ((routes & mask) || (routes && admission_pressure(proxy, routes) != NET_UPSTREAM_LIMIT)) {
            return false;
        }
    }
    return true;
}

static void dispatch_waiters(evutil_socket_t fd, short events, void *context)
{
    (void)fd;
    (void)events;
    struct proxy *p = context;
    while (p->queued_head) {
        uint64_t now = trace_now().mono_ns;
        unsigned ready = 0;
        struct proxy_request *request = select_waiter(p, now, &ready);
        if (!request) {
            break;
        }
        if (!request->connection) {
            remove_waiter(request);
        } else if (request_due(request, now)) {
            expire_request(-1, 0, request);
        } else {
            p->stats.queue_bypassed += request != p->queued_head && !request->count;
            admit_request(request, ready);
        }
    }
}

static bool read_limit(const char *name, unsigned fallback, unsigned min, unsigned max, unsigned *out)
{
    const char *value = getenv(name);
    if (!value) {
        *out = fallback;
        return true;
    }
    if (*value && strspn(value, "0123456789") == strlen(value)) {
        unsigned long parsed = strtoul(value, NULL, 10);
        if (parsed >= min && parsed <= max) {
            *out = (unsigned)parsed;
            return true;
        }
    }
    fprintf(stderr, "invalid integer setting: %s\n", name);
    return false;
}

static void measure_lag(evutil_socket_t fd, short events, void *context)
{
    (void)fd;
    (void)events;
    struct proxy *p = context;
    uint64_t now = trace_now().mono_ns;
    uint64_t late = now > p->lag_due_ns ? (now - p->lag_due_ns) / 1000 : 0;
    if (late > p->stats.reactor_lag_us) {
        p->stats.reactor_lag_us = late;
    }
    p->lag_due_ns = now + 100000000;
}

static void apply_registry_limits(struct proxy *proxy)
{
    for (unsigned i = 0; i < MCP_UPSTREAMS_MAX; i++) {
        unsigned configured = proxy->routing->bindings[i].max_active;
        proxy->upstream_limit[i] = configured ? configured : proxy->max_active;
    }
}

void proxy_publish(struct proxy *proxy, struct route_snapshot *snapshot)
{
    proxy->write_lease_until = 0;
    catalog_cursors_clear(proxy->catalog_cursors);
    mrtr_clear(proxy->mrtr);
    if (snapshot->faults) {
        if (proxy->snapshot && !strcmp(proxy->routing->fault_rule_version, snapshot->config.fault_rule_version)) {
            fault_free(snapshot->faults);
            snapshot->faults = fault_retain(proxy->snapshot->faults);
        } else {
            fault_activate(snapshot->faults);
        }
    }
    route_snapshot_release(proxy->snapshot);
    proxy->snapshot = snapshot;
    proxy->routing = &snapshot->config;
    proxy->refreshing_routes = 0;
    memset(proxy->last_catalog_ns, 0, sizeof(proxy->last_catalog_ns));
    memset(proxy->last_call_ns, 0, sizeof(proxy->last_call_ns));
    if (snapshot->principals) {
        revalidate_authorization(proxy, snapshot->principals);
    }
    apply_registry_limits(proxy);
    for (unsigned i = 0; i < MCP_UPSTREAMS_MAX; i++) {
        json_object_put(proxy->catalog[i].result);
        proxy->catalog[i] = (struct catalog_cache){0};
    }
    subscriptions_changed(proxy->subscriptions, false);
    wake_queue(proxy);
}

static bool configure_mrtr(struct proxy *p, const char *param_header_tool)
{
    const char *path = getenv("MCPGUARD_MRTR_CONFIG");
    const char *single = getenv("MCPGUARD_MRTR_TOOL");
    const char *forms = getenv("MCPGUARD_MRTR_FORMS");
    const char *url = getenv("MCPGUARD_MRTR_URL");
    struct mrtr_config *config = &p->mrtr_config;
    if (path) {
        if (single || forms || url || getenv("MCPGUARD_MRTR_TTL_MS") || !mrtr_config_read(config, path)) {
            return false;
        }
    } else {
        if (url && (!single || !mrtr_url_valid(url))) {
            fputs("MRTR URL support requires an explicit tool and approved HTTPS URL\n", stderr);
            return false;
        }
        if (forms && strcmp(forms, "off") && (!single || strcmp(forms, "on"))) {
            return false;
        }
        if (!single) {
            return true;
        }
        if (!*single || strlen(single) > MCP_NAME_MAX) {
            return false;
        }
        struct mrtr_rule *rule = &config->rules[0];
        if (!read_limit("MCPGUARD_MRTR_TTL_MS", 30000, 1, 120000, &rule->ttl_ms)) {
            return false;
        }
        strcpy(rule->name, single);
        if (url) {
            strcpy(rule->url, url);
        }
        rule->forms = forms && !strcmp(forms, "on");
        rule->rounds = 3;
        rule->pending = rule->per_client = config->pending = MCP_MRTR_TICKETS;
        config->count = 1;
    }
    if (security_mode(p->security) != SECURITY_FULL || !p->routing->registry) {
        return false;
    }
    for (unsigned i = 0; i < config->count; i++) {
        const struct mrtr_rule *rule = &config->rules[i];
        size_t index = MCP_UPSTREAMS_MAX;
        if (!find_tool(p, rule->name, &index) || p->routing->legacy_upstream[index] ||
            (param_header_tool && !strcmp(param_header_tool, rule->name))) {
            return false;
        }
        p->mrtr_can_input |= rule->forms || rule->url[0];
    }
    p->mrtr = mrtr_open(config->pending);
    return p->mrtr != NULL;
}

static bool upstream_credentials_valid(const struct proxy *proxy)
{
    for (size_t i = 0; i < MCP_UPSTREAMS_MAX; i++) {
        const char *setting = proxy->routing->bindings[i].auth_env;
        if (!*setting) {
            continue;
        }
        const char *token = getenv(setting);
        if (security_mode(proxy->security) != SECURITY_FULL || !security_token_valid(token)) {
            return false;
        }
        char header[264];
        snprintf(header, sizeof(header), "Bearer %s", token);
        bool shared = security_modern_authorized(proxy->security, header) ||
            security_token_matches(getenv("MCPGUARD_TOKEN"), header) ||
            security_token_matches(getenv("MCPGUARD_ADMIN_TOKEN"), header) ||
            security_token_matches(getenv("MCPGUARD_ADMIN_READ_TOKEN"), header);
        OPENSSL_cleanse(header, sizeof(header));
        for (size_t j = 0; j < i; j++) {
            const char *other = proxy->routing->bindings[j].auth_env;
            shared |= *other && !strcmp(token, getenv(other));
        }
        if (shared) {
            return false;
        }
    }
    return true;
}

bool proxy_init(struct proxy *p)
{
    const char *queue_policy = getenv("MCPGUARD_QUEUE_POLICY");
    p->single_refresh = queue_policy && !strcmp(queue_policy, "branch-refresh");
    p->adaptive_branches = queue_policy && !strcmp(queue_policy, "adaptive-branch");
    p->catalog_branches = p->single_refresh || p->adaptive_branches || (queue_policy && !strcmp(queue_policy, "branch"));
    if (queue_policy && strcmp(queue_policy, "fifo") && strcmp(queue_policy, "disjoint") && !p->catalog_branches) {
        fputs("MCPGUARD_QUEUE_POLICY must be fifo, disjoint, branch, branch-refresh or adaptive-branch\n", stderr);
        return false;
    }
    p->queue_disjoint = p->catalog_branches || (queue_policy && !strcmp(queue_policy, "disjoint"));
    unsigned page_size;
    if (!read_limit("MCPGUARD_DOWNSTREAM_PAGE_SIZE", 0, 0, SECURITY_PRINCIPAL_TOOLS, &page_size) ||
        (page_size && (!security_has_principals(p->security) || !(p->catalog_cursors = catalog_cursors_open(page_size))))) {
        fputs("Downstream catalog pagination requires trusted principals and a bounded page size\n", stderr);
        return false;
    }
    if (!upstream_credentials_valid(p)) {
        fputs("Upstream bearer credentials require separate trusted modern HTTPS bindings\n", stderr);
        return false;
    }
    if (!upstream_pool_configure_dns(p->pool, p->routing, getenv("MCPGUARD_UPSTREAM_DNS_SERVER"))) {
        fputs("Trusted upstream DNS requires an explicit loopback resolver with a port\n", stderr);
        return false;
    }
    const char *subscriptions = getenv("MCPGUARD_SUBSCRIPTIONS");
    if (subscriptions && strcmp(subscriptions, "off")) {
        unsigned lifetime, coalesce_ms;
        if (strcmp(subscriptions, "on") || security_mode(p->security) != SECURITY_FULL || !p->routing->registry ||
            !read_limit("MCPGUARD_SUBSCRIPTION_SECONDS", 30, 1, 120, &lifetime) ||
            !read_limit("MCPGUARD_SUBSCRIPTION_COALESCE_MS", 200, 1, 1000, &coalesce_ms) ||
            !(p->subscriptions = subscriptions_open(p->base, lifetime, coalesce_ms))) {
            fputs("Subscriptions require an explicit full-security registry and bounded lifetime\n", stderr);
            return false;
        }
    }
    if (!read_limit("MCPGUARD_MAX_ACTIVE", MAX_REQUESTS, 1, 64, &p->max_active) ||
        !read_limit("MCPGUARD_MAX_QUEUE", 0, 0, 128, &p->max_queued) ||
        !read_limit("MCPGUARD_QUEUE_MS", 250, 1, 5000, &p->queue_ms) ||
        !read_limit("MCPGUARD_DEADLINE_MS", 0, 0, 10000, &p->deadline_ms) ||
        !read_limit("MCPGUARD_CATALOG_RETRIES", 0, 0, 2, &p->catalog_retries) ||
        !read_limit("MCPGUARD_CATALOG_PAGES", 1, 1, CATALOG_PAGE_MAX, &p->catalog_pages) ||
        !read_limit("MCPGUARD_CIRCUIT_FAILURES", 0, 0, 64, &p->circuit_limits.failures) ||
        !read_limit("MCPGUARD_CIRCUIT_OPEN_MS", 1000, 10, 60000, &p->circuit_limits.open_ms)) {
        return false;
    }
    const char *param_header_tool = getenv("MCPGUARD_PARAM_HEADER_TOOL");
    if (param_header_tool) {
        size_t index = MCP_UPSTREAMS_MAX;
        if (security_mode(p->security) != SECURITY_FULL || !p->routing->registry ||
            !find_tool(p, param_header_tool, &index) || p->routing->legacy_upstream[index]) {
            fputs("Parameter headers require one registered modern tool in full security mode without MRTR for that tool\n",
                  stderr);
            return false;
        }
        p->param_header_tool = param_header_tool;
    }
    if (!configure_mrtr(p, param_header_tool)) {
        fputs("MRTR requires valid opt-in rules for registered modern tools in full security mode\n", stderr);
        return false;
    }
    if (!p->routing->registry && (

        !read_limit("MCPGUARD_DOCUMENTS_ACTIVE", p->max_active, 1, 64, &p->upstream_limit[0]) ||
        !read_limit("MCPGUARD_OPERATIONS_ACTIVE", p->max_active, 1, 64, &p->upstream_limit[1]))) {
        return false;
    }
    if (p->routing->registry) {
        if (getenv("MCPGUARD_DOCUMENTS_ACTIVE") || getenv("MCPGUARD_OPERATIONS_ACTIVE")) {
            fputs("registry max_active conflicts with classic upstream limit setting\n", stderr);
            return false;
        }
        apply_registry_limits(p);
    }
    const char *compat = getenv("MCPGUARD_LEGACY");
    if (compat && strcmp(compat, "on") && strcmp(compat, "off")) {
        fputs("invalid MCPGUARD_LEGACY setting\n", stderr);
        return false;
    }
    if (compat && !strcmp(compat, "on")) {
        unsigned ttl;
        if (!read_limit("MCPGUARD_LEGACY_TTL_SECONDS", 300, 1, 3600, &ttl) ||
            !(p->legacy = legacy_new(ttl))) {
            return false;
        }
    }
    p->dispatch_queue = evtimer_new(p->base, dispatch_waiters, p);
    if (!p->dispatch_queue) {
        return false;
    }
    if (!p->expose_metrics) {
        return true;
    }
    struct timeval tick = {0, 100000};
    p->lag_tick = event_new(p->base, -1, EV_PERSIST, measure_lag, p);
    p->lag_due_ns = trace_now().mono_ns + 100000000;
    return p->lag_tick && event_add(p->lag_tick, &tick) == 0;
}

bool proxy_forward(struct proxy *proxy, struct evhttp_request *http, json_object *root,
                   const struct mcp_request *rpc, bool list, struct trace *trace, const char *session)
{
    proxy->stats.offered++;
    json_object *cursor = NULL;
    if (list && proxy->catalog_pages > 1 && json_object_object_get_ex(rpc->params, "cursor", &cursor) && cursor) {
        trace->local_rpc_error = -32602;
        send_json(http, 400, mcp_error(rpc->id, -32602, "Gateway catalog has no downstream cursor", NULL));
        return false;
    }
    bool has_state = !list && json_object_object_get_ex(rpc->params, "requestState", NULL);
    bool has_answers = !list && json_object_object_get_ex(rpc->params, "inputResponses", NULL);
    if (has_answers && (!has_state || !proxy->mrtr_can_input)) {
        trace->local_rpc_error = -32602;
        send_json(http, 400, mcp_error(rpc->id, -32602, "Multi-round tool continuation is not enabled", NULL));
        return false;
    }
    struct security_policy *policy = proxy->snapshot && proxy->snapshot->policy ?
        proxy->snapshot->policy : security_startup_policy(proxy->security);
    if (!list && !security_principal_allows(trace->principal, rpc->name)) {
        trace->local_rpc_error = -32603;
        trace_policy(proxy, trace, trace->start, "tool_not_authorized", NULL);
        send_json(http, 403, security_error(rpc->id, "tool_not_authorized"));
        return false;
    }
    size_t chosen = MCP_UPSTREAMS_MAX;
    const struct route_tool *selected = list ? NULL : find_tool(proxy, rpc->name, &chosen);
    if (!list && !selected) {
        trace->local_rpc_error = -32602;
        send_json(http, 400, mcp_error(rpc->id, -32602, "Unregistered tool", NULL));
        return false;
    }
    if (selected && route_effect_requires_full(selected->effect) && security_mode(proxy->security) != SECURITY_FULL) {
        trace->local_rpc_error = -32603;
        trace_policy(proxy, trace, trace->start, "write_requires_full_security", NULL);
        send_json(http, 403, security_error(rpc->id, "write_requires_full_security"));
        return false;
    }
    enum net_reason quota = principal_admission(proxy, trace->principal);
    if (quota != NET_OK) {
        net_response_reason(&proxy->stats, http, quota);
        trace->local_rpc_error = -32603;
        send_json(http, 503, mcp_error(rpc->id, -32603, "Caller request capacity exhausted", NULL));
        return false;
    }
    unsigned char actor[MCP_MRTR_PRINCIPAL_BYTES] = {0};
    bool mrtr_actor = false;
    if (selected && !session && proxy->mrtr) {
        if (trace->principal) {
            memcpy(actor, trace->principal->actor, sizeof(actor));
            mrtr_actor = trace->principal->mrtr;
        } else {
            mrtr_actor = mrtr_principal(evhttp_find_header(evhttp_request_get_input_headers(http), "Authorization"), actor);
        }
    }
    const struct mrtr_rule *mrtr_rule = selected && !session && proxy->mrtr && !proxy->routing->legacy_upstream[chosen] &&
        mrtr_actor ?
        mrtr_rule_find(&proxy->mrtr_config, selected->public_name) : NULL;
    json_object *caps = mcp_field(mcp_field(rpc->params, "_meta", json_type_object), MCP_META_CAPS, json_type_object);
    json_object *elicitation = mcp_field(caps, "elicitation", json_type_object);
    bool mrtr_forms = mrtr_rule && mrtr_rule->forms && mcp_field(elicitation, "form", json_type_object);
    const char *mrtr_url = mrtr_rule && mrtr_rule->url[0] && mcp_field(elicitation, "url", json_type_object) ?
        mrtr_rule->url : NULL;
    if (has_state && !mrtr_rule) {
        trace->local_rpc_error = -32602;
        send_json(http, 400, mcp_error(rpc->id, -32602, "Multi-round tool continuation is not enabled", NULL));
        return false;
    }
    if (selected && revocation_contains(&proxy->revoked, selected->public_name)) {
        trace->local_rpc_error = -32603;
        trace_policy(proxy, trace, trace->start, "tool_revoked", proxy->routing->bindings[chosen].server);
        audit_block(selected->public_name, "tool_revoked");
        send_json(http, 403, security_error(rpc->id, "tool_revoked"));
        return false;
    }
    const char *blocked = selected ? write_gate(proxy, selected, proxy->snapshot, trace_now().mono_ns) : NULL;
    if (blocked) {
        trace->local_rpc_error = -32603;
        trace_policy(proxy, trace, trace->start, blocked, proxy->routing->bindings[chosen].server);
        audit_block(selected->public_name, blocked);
        send_json(http, 503, security_error(rpc->id, blocked));
        return false;
    }
    enum security_mode mode = security_mode(proxy->security);
    if (!list && mode != SECURITY_OFF) {
        struct trace_clock started = trace_now();
        if (!security_rate(proxy->security, selected->public_name)) {
            trace->local_rpc_error = -32603;
            trace_policy(proxy, trace, started, "request_rate", proxy->routing->bindings[chosen].server);
            audit_block(selected->public_name, "request_rate");
            send_json(http, 429, security_error(rpc->id, "request_rate"));
            return false;
        }
        const char *reason = security_inspect(policy, SECURITY_ARGUMENTS,
            selected->public_name, mcp_field(rpc->params, "arguments", json_type_object));
        if (!reason && has_answers) {
            reason = mrtr_forms || mrtr_url ? security_inspect(policy, SECURITY_ARGUMENTS, selected->public_name,
                mcp_field(rpc->params, "inputResponses", json_type_object)) : "mrtr_input_unavailable";
        }
        trace_policy(proxy, trace, started, reason, proxy->routing->bindings[chosen].server);
        if (reason) {
            trace->local_rpc_error = -32603;
            audit_block(selected->public_name, reason);
            send_json(http, 403, security_error(rpc->id, reason));
            return false;
        }
    }
    unsigned mask = 0;
    for (unsigned i = 0; i < MCP_UPSTREAMS_MAX; i++) {
        if (proxy->routing->ports[i] && (list || i == chosen)) {
            mask |= 1U << i;
        }
    }
    enum net_reason pressure = admission_pressure(proxy, mask);
    if (pressure == NET_OK && list && (proxy->refreshing_routes & mask)) {
        pressure = NET_UPSTREAM_LIMIT;
    }
    bool bypass = pressure == NET_OK && disjoint_arrival(proxy, mask, list);
    bool wait = pressure != NET_OK || (proxy->queued_head && !bypass);
    if ((wait && proxy->stats.queued >= proxy->max_queued) ||
        proxy->count >= proxy->max_active + proxy->max_queued) {
        enum net_reason reason = proxy->max_queued ? NET_QUEUE_FULL : pressure;
        net_response_reason(&proxy->stats, http, reason);
        trace->local_rpc_error = -32603;
        send_json(http, 503, mcp_error(rpc->id, -32603, "Gateway busy", NULL));
        return false;
    }

    struct proxy_request *request = calloc(1, sizeof(*request));
    if (!request) {
        net_response_reason(&proxy->stats, http, NET_INTERNAL);
        evhttp_send_error(http, 500, NULL);
        return false;
    }
    request->mrtr_rule = mrtr_rule;
    if (mrtr_rule && mrtr_rule->operation_ms) {
        request->mrtr_deadline = trace->start.mono_ns + (uint64_t)mrtr_rule->operation_ms * 1000000;
    }
    request->mrtr_forms = mrtr_forms;
    request->mrtr_url = mrtr_url;
    memcpy(request->mrtr_actor, actor, sizeof(actor));
    if (has_state) {
        const char *handle = mcp_string(rpc->params, "requestState", MCP_MRTR_HANDLE_BYTES - 1);
        json_object *state = NULL;
        if (!mrtr_consume(proxy->mrtr, mrtr_rule, trace_now().mono_ns, actor, handle,
            mcp_field(rpc->params, "arguments", json_type_object), rpc->id,
            mcp_field(rpc->params, "inputResponses", json_type_object), mrtr_forms, mrtr_url != NULL,
            &state, &request->mrtr_round, &request->mrtr_expires, &request->mrtr_deadline)) {
            free(request);
            trace->local_rpc_error = -32602;
            send_json(http, 400, mcp_error(rpc->id, -32602, "Invalid or expired continuation", NULL));
            return false;
        }
        if (state) {
            json_object_object_add(rpc->params, "requestState", state);
        } else {
            json_object_object_del(rpc->params, "requestState");
        }
    }
    request->proxy = proxy;
    request->routing = proxy->routing;
    request->snapshot = proxy->snapshot;
    request->policy = policy;
    request->faults = request->snapshot && request->snapshot->faults ? request->snapshot->faults : proxy->faults;
    if (request->snapshot) {
        request->snapshot->references++;
    }
    request->http = http;
    request->connection = evhttp_request_get_connection(http);
    request->id = json_object_get(rpc->id);
    request->call = json_object_get(root);
    request->route_mask = mask;
    request->selected_tool = selected;
    if (selected) {
        request->secure_result = security_buffer_result(policy, selected->public_name);
        request->response.stream_mode = request->secure_result ? "secure_buffering" :
                                        mode == SECURITY_OFF ? "pass" : "event_inspection";
    }
    if (proxy->deadline_ms) {
        request->expires = trace->start.mono_ns + (uint64_t)proxy->deadline_ms * 1000000;
    }
    if (request->mrtr_deadline && (!request->expires || request->mrtr_deadline < request->expires)) {
        request->expires = request->mrtr_deadline;
    }
    if (wait) {
        request->queued_at = trace_now();
        request->queue_expires = request->queued_at.mono_ns + (uint64_t)proxy->queue_ms * 1000000;
    }
    request->list = list;
    request->trace = *trace;
    if (session) {
        memcpy(request->legacy_session, session, LEGACY_SESSION_SIZE);
    }
    request->next = proxy->active;
    proxy->active = request;
    proxy->count++;

    struct bufferevent *buffer = evhttp_connection_get_bufferevent(request->connection);
    request->peer_close = event_new(proxy->base, bufferevent_getfd(buffer), EV_CLOSED,
                                    on_peer_close, request);
    request->cancel = evtimer_new(proxy->base, cancel_ready, request);
    if (wait) {
        request->queue_peer_read = event_new(proxy->base, bufferevent_getfd(buffer), EV_READ,
                                            on_queued_peer_read, request);
    }
    if (request->expires || request->queue_expires) {
        request->deadline_timer = evtimer_new(proxy->base, expire_request, request);
    }
    if (!request->peer_close || !request->cancel || event_add(request->peer_close, NULL) != 0 ||
        (wait && (!request->queue_peer_read || event_add(request->queue_peer_read, NULL) != 0)) ||
        !arm_timeout(request)) {
        release_request(request);
        net_response_reason(&proxy->stats, http, NET_INTERNAL);
        evhttp_send_error(http, 500, NULL);
        return false;
    }
    evhttp_request_own(http);
    evhttp_connection_set_closecb(request->connection, on_connection_close, request);
    evhttp_request_set_on_complete_cb(http, send_complete, request);
    net_buffer_attach(&request->input, &proxy->stats, evhttp_request_get_input_buffer(http), NET_INPUT);
    net_buffer_attach(&request->output, &proxy->stats, bufferevent_get_output(buffer), NET_OUTPUT);
    if (!wait) {
        proxy->stats.queue_bypassed += bypass;
        admit_request(request, mask);
    } else {
        request->queued = true;
        request->state = QUEUED;
        if (proxy->queued_tail) {
            proxy->queued_tail->queue_next = request;
        } else {
            proxy->queued_head = request;
        }
        proxy->queued_tail = request;
        proxy->stats.queued_total++;
        if (++proxy->stats.queued > proxy->stats.peak_queued) {
            proxy->stats.peak_queued = proxy->stats.queued;
        }
        wake_queue(proxy);
    }
    return true;
}
