#define _POSIX_C_SOURCE 200809L
#include "legacy.h"
#include "upstream.h"
#include "live_calls.h"
#include "upstream_dns.h"
#include "param_headers.h"
#include "security.h"
#include "protocol.h"
#include "mrtr.h"
#include "sse.h"

#include <curl/curl.h>
#include <event2/buffer.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/tcp.h>
#include <netinet/in.h>
#include <openssl/crypto.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <unistd.h>

#define SSE_STREAM_MAX (4U * 1024U * 1024U)
#define LEGACY_CLEANUP_MAX 16U
#define TLS_CA_MAX (128U * 1024U)

struct upstream_pool {
    CURLM *multi;
    struct event_base *base;
    struct event *timer;
    struct net_stats *stats;
    struct upstream_task *cleanup;
    unsigned cleanup_count;
    struct curl_blob ca;
    struct upstream_dns *dns;
    bool tcp_info;
};

enum outbound_phase { MODERN, LEGACY_INITIALIZE, LEGACY_NOTIFY, LEGACY_CALL, LEGACY_CLOSE };

struct upstream_task {
    struct upstream_pool *pool;
    CURL *easy;
    struct curl_slist *headers;
    struct curl_slist *resolve;
    struct evbuffer *body;
    struct sse_parser sse;
    struct event *resume;
    struct upstream_handlers handlers;
    struct transport_fault fault;
    void *context;
    json_object *id;
    json_object *final;
    size_t received;
    long status;
    bool streaming;
    bool paused;
    bool backpressure;
    struct trace trace;
    const char *upstream;
    struct net_buffer buffers[3];
    bool counted;
    uint64_t paused_at;
    uint64_t deadline_ns;
    uint64_t timeout_ms;
    enum outbound_phase phase;
    CURLcode curl_code;
    bool submitted, curl_finished, headers_seen, body_seen;
    unsigned port;
    char *legacy_payload;
    const char *init_id;
    bool session_offered;
    bool session_confirmed;
    bool https, resolved_dns;
    char address[MCP_UPSTREAM_IP_MAX + 1], tls_name[MCP_UPSTREAM_TLS_NAME_MAX + 1];
    struct upstream_task *cleanup_next;
    char session[129];
};

static void account_paused(struct upstream_task *task)
{
    if (task->paused_at) {
        task->pool->stats->backpressure_us += (trace_now().mono_ns - task->paused_at) / 1000;
        task->paused_at = 0;
    }
}

static void destroy_task(struct upstream_task *task)
{
    account_paused(task);
    if (task->counted) {
        task->pool->stats->upstream--;
        task->pool->stats->upstream_completed++;
        task->pool->stats->upstream_handle_us += (trace_now().mono_ns - task->trace.start.mono_ns) / 1000;
    }
    for (unsigned i = 0; i < 3; i++) {
        net_buffer_detach(&task->buffers[i]);
    }
    if (task->backpressure) {
        fputs("sse_backpressure=applied\n", stderr);
    }
    if (task->resume) {
        event_free(task->resume);
    }
    if (task->easy) {
        curl_easy_cleanup(task->easy);
    }
    for (struct curl_slist *header = task->headers; header; header = header->next) {
        if (!strncmp(header->data, "Authorization:", sizeof("Authorization:") - 1)) {
            OPENSSL_cleanse(header->data, strlen(header->data));
        }
    }
    curl_slist_free_all(task->headers);
    curl_slist_free_all(task->resolve);
    if (task->body) {
        evbuffer_free(task->body);
    }
    if (task->sse.line) {
        evbuffer_free(task->sse.line);
    }
    if (task->sse.data) {
        evbuffer_free(task->sse.data);
    }
    json_object_put(task->id);
    json_object_put(task->final);
    free(task->legacy_payload);
    free(task);
}

static const char *transport_result(const struct upstream_task *task)
{
    if (!task->curl_finished) {
        return task->submitted ? "cancelled" : "not_submitted";
    }
    switch (task->curl_code) {
    case CURLE_OK: return "ok";
    case CURLE_COULDNT_CONNECT: return "connect_failed";
    case CURLE_OPERATION_TIMEDOUT: return "timeout";
    case CURLE_GOT_NOTHING: return "peer_closed";
    case CURLE_RECV_ERROR: return "receive_failed";
    case CURLE_PARTIAL_FILE: return "partial_response";
    case CURLE_SEND_ERROR: return "send_failed";
    case CURLE_WRITE_ERROR: return "callback_error";
    case CURLE_PEER_FAILED_VERIFICATION: return "tls_verification_failed";
    case CURLE_SSL_CONNECT_ERROR: return "tls_handshake_failed";
    case CURLE_SSL_CACERT_BADFILE: return "tls_ca_invalid";
    default: return "other";
    }
}

static void finish_upstream_trace(struct upstream_task *task, bool failed, json_object *message)
{
    if (!task->trace.sink) {
        return;
    }
    curl_off_t first = 0;
    curl_off_t bytes = 0, connect = 0, uploaded = 0;
    long status = 0, http_version = 0;
    curl_socket_t socket_fd = CURL_SOCKET_BAD;
    struct tcp_info info = {0};
    socklen_t info_size = sizeof(info);
    bool observed_tcp = false;
    if (task->easy) {
        curl_easy_getinfo(task->easy, CURLINFO_STARTTRANSFER_TIME_T, &first);
        curl_easy_getinfo(task->easy, CURLINFO_SIZE_DOWNLOAD_T, &bytes);
        curl_easy_getinfo(task->easy, CURLINFO_RESPONSE_CODE, &status);
        curl_easy_getinfo(task->easy, CURLINFO_HTTP_VERSION, &http_version);
        curl_easy_getinfo(task->easy, CURLINFO_CONNECT_TIME_T, &connect);
        curl_easy_getinfo(task->easy, CURLINFO_SIZE_UPLOAD_T, &uploaded);
        if (task->pool->tcp_info && task->curl_finished &&
            curl_easy_getinfo(task->easy, CURLINFO_ACTIVESOCKET, &socket_fd) == CURLE_OK &&
            socket_fd != CURL_SOCKET_BAD && getsockopt(socket_fd, IPPROTO_TCP, TCP_INFO, &info, &info_size) == 0 &&
            info_size >= offsetof(struct tcp_info, tcpi_total_retrans) + sizeof(info.tcpi_total_retrans)) {
            observed_tcp = true;
        }
    }
    int64_t rpc = trace_error_code(message);
    json_object *result = mcp_field(message, "result", json_type_object);
    bool tool_error = json_object_get_boolean(mcp_field(result, "isError", json_type_boolean));
    static const char *const phases[] = {"modern", "legacy_initialize", "legacy_notify", "legacy_call", "legacy_close"};
    const char *version = http_version == CURL_HTTP_VERSION_2_0 ? "2" :
        http_version == CURL_HTTP_VERSION_1_1 ? "1.1" : http_version == CURL_HTTP_VERSION_1_0 ? "1.0" :
        http_version == CURL_HTTP_VERSION_3 ? "3" : NULL;
    live_upstream(&task->trace, task->upstream, (int)status, transport_result(task), task->submitted);
    trace_finish(&task->trace, "mcp.upstream.request", 3, (struct trace_details){
        .upstream = task->upstream, .http_status = (int)status, .rpc_code = rpc,
        .first_byte_us = first > 0 ? (uint64_t)first : 0, .upstream_timeout_ms = task->timeout_ms,
        .bytes = bytes > 0 ? (uint64_t)bytes : 0, .failed = failed || status >= 400 || rpc != 0 || tool_error,
        .transport_result = transport_result(task), .transport_phase = phases[task->phase], .http_version = version,
        .curl_code = task->curl_finished ? (int)task->curl_code : -1, .transfer_submitted = task->submitted,
        .response_headers = task->headers_seen, .response_body = task->body_seen, .upstream_tool_error = tool_error,
        .transport_connect_us = connect > 0 ? (uint64_t)connect : 0,
        .transport_uploaded_bytes = uploaded > 0 ? (uint64_t)uploaded : 0, .tcp_info = observed_tcp,
        .tcp_rtt_us = info.tcpi_rtt, .tcp_total_retrans = info.tcpi_total_retrans});
}

static bool legacy_result_valid(json_object *message, json_object *id)
{
    json_object *result = mcp_field(message, "result", json_type_object);
    json_object *kind = NULL;
    if (result && !json_object_object_get_ex(result, "resultType", &kind)) {
        json_object_object_add(result, "resultType", json_object_new_string("complete"));
    }
    return mcp_response_valid(message, id);
}

static bool schedule_legacy_delete(struct upstream_task *task);

static void complete_task(struct upstream_task *task, int status, json_object *message, bool sse)
{
    finish_upstream_trace(task, !message, message);
    struct upstream_handlers handlers = task->handlers;
    void *context = task->context;
    if (!schedule_legacy_delete(task)) {
        curl_multi_remove_handle(task->pool->multi, task->easy);
        destroy_task(task);
    }
    handlers.done(context, status, message, sse);
}

static void finish_negotiation(struct upstream_task *task, CURLcode code);
static void finish_legacy_delete(struct upstream_task *task);

static void finish_task(struct upstream_task *task, CURLcode code)
{
    task->curl_code = code;
    task->curl_finished = true;
    if (task->phase == LEGACY_CLOSE) {
        finish_legacy_delete(task);
        return;
    }
    if (task->phase == LEGACY_INITIALIZE || task->phase == LEGACY_NOTIFY) {
        finish_negotiation(task, code);
        return;
    }
    if (task->fault.applied && *task->fault.applied) {
        complete_task(task, task->fault.status, NULL, false);
        return;
    }
    int status = code == CURLE_OPERATION_TIMEDOUT ? 504 : 502;
    if (code != CURLE_OK) {
        fprintf(stderr, "upstream_transport=%s received=%zu\n", curl_easy_strerror(code), task->received);
    }
    json_object *message = NULL;
    if (code == CURLE_OK && task->streaming && task->final) {
        status = 200;
        message = json_object_get(task->final);
    } else if (code == CURLE_OK && !task->streaming) {
        char *media = NULL;
        curl_easy_getinfo(task->easy, CURLINFO_CONTENT_TYPE, &media);
        if ((task->status == 200 || (task->status >= 400 && task->status <= 599)) &&
            mcp_json_media(media)) {
            message = mcp_parse(evbuffer_pullup(task->body, -1), evbuffer_get_length(task->body));
            bool state_result = task->phase == MODERN && task->status == 200 && task->handlers.allow_state_continuation &&
                                mrtr_input_required(message, task->id, task->handlers.allow_form_continuation,
                                                    task->handlers.approved_continuation_url);
            if ((state_result || (task->phase == LEGACY_CALL ? legacy_result_valid(message, task->id) :
                 mcp_response_valid(message, task->id))) &&
                (task->status == 200 || mcp_field(message, "error", json_type_object))) {
                status = (int)task->status;
            } else {
                json_object_put(message);
                message = NULL;
            }
        }
    }
    complete_task(task, status, message, task->streaming && message);
}

static void pump(struct upstream_pool *pool, curl_socket_t socket, int flags)
{
    int running;
    if (curl_multi_socket_action(pool->multi, socket, flags, &running) != CURLM_OK) {
        fputs("libcurl multi event loop failed\n", stderr);
        event_base_loopbreak(pool->base);
        return;
    }
    int available;
    CURLMsg *message;
    while ((message = curl_multi_info_read(pool->multi, &available))) {
        if (message->msg == CURLMSG_DONE) {
            struct upstream_task *task = NULL;
            curl_easy_getinfo(message->easy_handle, CURLINFO_PRIVATE, &task);
            finish_task(task, message->data.result);
        }
    }
}

static void socket_ready(evutil_socket_t socket, short events, void *context)
{
    int flags = 0;
    if (events & EV_READ) {
        flags |= CURL_CSELECT_IN;
    }
    if (events & EV_WRITE) {
        flags |= CURL_CSELECT_OUT;
    }
    pump(context, socket, flags);
}

static int watch_socket(CURL *easy, curl_socket_t socket, int interest, void *context, void *previous)
{
    (void)easy;
    struct upstream_pool *pool = context;
    if (previous) {
        curl_multi_assign(pool->multi, socket, NULL);
        event_free(previous);
    }
    if (interest == CURL_POLL_REMOVE || interest == CURL_POLL_NONE) {
        return 0;
    }
    short flags = EV_PERSIST;
    if (interest == CURL_POLL_IN || interest == CURL_POLL_INOUT) {
        flags |= EV_READ;
    }
    if (interest == CURL_POLL_OUT || interest == CURL_POLL_INOUT) {
        flags |= EV_WRITE;
    }
    struct event *watch = event_new(pool->base, socket, flags, socket_ready, pool);
    if (!watch) {
        return -1;
    }
    if (event_add(watch, NULL) != 0 || curl_multi_assign(pool->multi, socket, watch) != CURLM_OK) {
        event_free(watch);
        return -1;
    }
    return 0;
}

static void timer_ready(evutil_socket_t fd, short events, void *context)
{
    (void)fd;
    (void)events;
    pump(context, CURL_SOCKET_TIMEOUT, 0);
}

static int watch_timer(CURLM *multi, long milliseconds, void *context)
{
    (void)multi;
    struct upstream_pool *pool = context;
    evtimer_del(pool->timer);
    if (milliseconds < 0) {
        return 0;
    }
    struct timeval delay = {milliseconds / 1000, (milliseconds % 1000) * 1000};
    return evtimer_add(pool->timer, &delay);
}

static bool load_ca(const char *path, struct curl_blob *ca)
{
    int fd = open(path, O_RDONLY | O_CLOEXEC | O_NONBLOCK | O_NOFOLLOW);
    if (fd < 0) {
        return false;
    }
    struct stat stat;
    bool valid = fstat(fd, &stat) == 0 && S_ISREG(stat.st_mode) && stat.st_size > 0 && stat.st_size <= TLS_CA_MAX;
    size_t length = valid ? (size_t)stat.st_size : 0, used = 0;
    unsigned char *data = length ? malloc(length) : NULL;
    while (data && used < length) {
        ssize_t bytes = read(fd, data + used, length - used);
        if (bytes < 0 && errno == EINTR) {
            continue;
        }
        if (bytes <= 0) {
            break;
        }
        used += (size_t)bytes;
    }
    close(fd);
    if (!data || used != length) {
        free(data);
        return false;
    }
    *ca = (struct curl_blob){data, length, CURL_BLOB_NOCOPY};
    return true;
}

struct upstream_pool *upstream_pool_new(struct event_base *base, struct net_stats *stats, const char *ca_file)
{
    struct upstream_pool *pool = calloc(1, sizeof(*pool));
    if (!pool) {
        return NULL;
    }
    if (ca_file && !load_ca(ca_file, &pool->ca)) {
        fputs("Unable to load configured upstream CA\n", stderr);
        free(pool);
        return NULL;
    }
    pool->base = base;
    pool->stats = stats;
    const char *tcp_info = getenv("MCPGUARD_UPSTREAM_TCP_INFO");
    pool->tcp_info = tcp_info && !strcmp(tcp_info, "on");
    pool->multi = curl_multi_init();
    pool->timer = evtimer_new(base, timer_ready, pool);
    if (!pool->multi || !pool->timer ||
        curl_multi_setopt(pool->multi, CURLMOPT_SOCKETFUNCTION, watch_socket) ||
        curl_multi_setopt(pool->multi, CURLMOPT_SOCKETDATA, pool) ||
        curl_multi_setopt(pool->multi, CURLMOPT_TIMERFUNCTION, watch_timer) ||
        curl_multi_setopt(pool->multi, CURLMOPT_TIMERDATA, pool) ||
        curl_multi_setopt(pool->multi, CURLMOPT_MAX_TOTAL_CONNECTIONS, 64L)) {
        upstream_pool_free(pool);
        return NULL;
    }
    return pool;
}

bool upstream_pool_configure_dns(struct upstream_pool *pool, const struct route_config *routing, const char *server)
{
    for (size_t i = 0; i < MCP_UPSTREAMS_MAX; i++) {
        if (routing->bindings[i].dns_family) {
            pool->dns = upstream_dns_open(pool->base, routing, server);
            return pool->dns != NULL;
        }
    }
    return true;
}

void upstream_pool_free(struct upstream_pool *pool)
{
    if (pool) {
        upstream_dns_close(pool->dns);
        while (pool->cleanup) {
            finish_legacy_delete(pool->cleanup);
        }
        if (pool->multi) {
            curl_multi_cleanup(pool->multi);
        }
        if (pool->timer) {
            event_free(pool->timer);
        }
        free(pool->ca.data);
        free(pool);
    }
}

static bool on_sse(void *context, const unsigned char *bytes, size_t length)
{
    struct upstream_task *task = context;
    json_object *message = mcp_parse(bytes, length);
    if (!message || task->final) {
        json_object_put(message);
        return false;
    }
    const char *rpc = mcp_string(message, "jsonrpc", 3);
    const char *method = mcp_string(message, "method", 64);
    json_object *value = NULL;
    bool notification = rpc && strcmp(rpc, "2.0") == 0 && method &&
        strncmp(method, "notifications/", 14) == 0 &&
        !json_object_object_get_ex(message, "id", &value) &&
        !json_object_object_get_ex(message, "error", &value) &&
        !json_object_object_get_ex(message, "result", &value);
    bool valid = notification;
    if (!valid && task->phase == LEGACY_INITIALIZE) {
        const char *init = mcp_string(message, "id", 64);
        valid = rpc && !strcmp(rpc, "2.0") && init && !strcmp(init, task->init_id) &&
                mcp_field(message, "result", json_type_object);
    } else if (!valid) {
        valid = task->phase == LEGACY_CALL ? legacy_result_valid(message, task->id) :
                mcp_response_valid(message, task->id);
    }
    if (!valid) {
        json_object_put(message);
        return false;
    }
    bool ok = true;
    if (notification) {
        if (task->phase != LEGACY_INITIALIZE && task->handlers.stream) {
            ok = task->handlers.stream(task->context, message);
        }
    } else {
        task->final = json_object_get(message);
    }
    json_object_put(message);
    return ok;
}

static size_t collect(char *bytes, size_t size, size_t count, void *context)
{
    struct upstream_task *task = context;
    size_t length = size * count;
    task->body_seen |= length != 0;
    if (task->status == 0) {
        char *media = NULL;
        curl_easy_getinfo(task->easy, CURLINFO_RESPONSE_CODE, &task->status);
        curl_easy_getinfo(task->easy, CURLINFO_CONTENT_TYPE, &media);
        task->streaming = task->phase != LEGACY_NOTIFY && task->phase != LEGACY_CLOSE &&
                          task->status == 200 && media &&
                          strncasecmp(media, "text/event-stream", 17) == 0 &&
                          (media[17] == '\0' || media[17] == ';');
    }
    if (task->streaming) {

        if (length > SSE_STREAM_MAX - task->received ||
            !sse_feed(&task->sse, (const unsigned char *)bytes, length, on_sse, task)) {
            return 0;
        }
        task->received += length;
        if (!task->paused && task->handlers.ready && !task->handlers.ready(task->context)) {
            task->backpressure = true;
            task->paused = true;
            task->paused_at = trace_now().mono_ns;
            task->pool->stats->backpressure_total++;
            if (curl_easy_pause(task->easy, CURLPAUSE_RECV) != CURLE_OK) {
                return 0;
            }
        }
    } else if (length > MCP_RESPONSE_MAX - evbuffer_get_length(task->body) ||
               evbuffer_add(task->body, bytes, length) != 0) {
        return 0;
    }
    return length;
}

static void resume_ready(evutil_socket_t fd, short events, void *context)
{
    (void)fd;
    (void)events;
    struct upstream_task *task = context;
    account_paused(task);
    task->paused = false;
    CURLcode result = curl_easy_pause(task->easy, CURLPAUSE_CONT);
    if (result != CURLE_OK) {
        finish_task(task, result);
    }
}

void upstream_resume(struct upstream_task *task)
{
    if (task && task->paused) {
        event_active(task->resume, EV_TIMEOUT, 0);
    }
}

void upstream_cancel(struct upstream_task *task)
{
    if (task) {
        finish_upstream_trace(task, true, NULL);
        if (schedule_legacy_delete(task)) {
            return;
        }
        curl_multi_remove_handle(task->pool->multi, task->easy);
        destroy_task(task);
    }
}

static size_t legacy_headers(char *line, size_t length, struct upstream_task *task)
{
    const char key[] = "Mcp-Session-Id:";
    if (length >= 5 && !strncmp(line, "HTTP/", 5)) {
        task->session_offered = false;
        task->session[0] = '\0';
    }
    if (length >= sizeof(key) - 1 && !strncasecmp(line, key, sizeof(key) - 1)) {
        bool duplicate = task->session_offered;
        task->session_offered = true;
        task->session[0] = '\0';
        size_t first = sizeof(key) - 1;
        size_t last = length;
        while (first < last && (line[first] == ' ' || line[first] == '\t')) {
            first++;
        }
        while (first < last && strchr("\r\n \t", line[last - 1]) && line[last - 1]) {
            last--;
        }
        if (!duplicate && last > first && last - first < sizeof(task->session)) {
            for (size_t i = first; i < last; i++) {
                if ((unsigned char)line[i] < 0x21 || (unsigned char)line[i] > 0x7e) {
                    return length;
                }
            }
            memcpy(task->session, line + first, last - first);
            task->session[last - first] = '\0';
        }
    }
    return length;
}

static curl_socket_t fault_socket(void *context, curlsocktype purpose, struct curl_sockaddr *address)
{
    (void)purpose;
    struct upstream_task *task = context;
    if (!*task->fault.stopped) {
        *task->fault.applied = true;
        return CURL_SOCKET_BAD;
    }
    return socket(address->family, address->socktype, address->protocol);
}

static size_t receive_headers(char *line, size_t size, size_t count, void *context)
{
    struct upstream_task *task = context;
    size_t length = size * count;
    if (length == 2 && line[0] == '\r' && line[1] == '\n') {
        long status = 0;
        curl_easy_getinfo(task->easy, CURLINFO_RESPONSE_CODE, &status);
        if (status >= 200) {
            task->headers_seen = true;
            if ((task->phase == MODERN || task->phase == LEGACY_CALL) &&
                task->fault.point == TRANSPORT_FAULT_HEADERS && !*task->fault.stopped) {
                *task->fault.applied = true;
                return 0;
            }
        }
    }
    return task->phase == LEGACY_INITIALIZE ? legacy_headers(line, length, task) : length;
}
static bool start_transfer(struct upstream_task *task, const char *method, const char *name,
                           const char *payload)
{
    bool modern = task->phase == MODERN;
    char url[MCP_UPSTREAM_TLS_NAME_MAX + 30];
    char method_header[80];
    char name_header[sizeof("Mcp-Name: ") + MCP_NAME_MAX];
    char session_header[160];
    const char *scheme = task->https ? "https" : "http";
    const char *address = task->address[0] ? task->address : "127.0.0.1";
    const char *host = task->tls_name[0] ? task->tls_name : address;
    bool ipv6 = strchr(host, ':') != NULL;
    snprintf(url, sizeof(url), "%s://%s%s%s:%u/mcp", scheme, ipv6 ? "[" : "", host, ipv6 ? "]" : "", task->port);
    snprintf(method_header, sizeof(method_header), "Mcp-Method: %s", method);
    snprintf(name_header, sizeof(name_header), "Mcp-Name: %s", name ? name : "");
    snprintf(session_header, sizeof(session_header), "Mcp-Session-Id: %s", task->session);
    char carrier[56];
    char trace_line[72];
    bool tracing = trace_header(&task->trace, carrier);
    if (tracing) {
        snprintf(trace_line, sizeof(trace_line), "traceparent: %s", carrier);
    }
    const char *values[] = {
        "Content-Type: application/json", "Accept: application/json, text/event-stream",
        modern ? "MCP-Protocol-Version: " MCP_VERSION :
            task->phase == LEGACY_INITIALIZE ? NULL : "MCP-Protocol-Version: " LEGACY_VERSION,
        modern ? method_header : NULL, tracing ? trace_line : NULL,
        modern && name ? name_header : NULL,
        task->session_confirmed ? session_header : NULL
    };
    for (size_t i = 0; i < sizeof(values) / sizeof(values[0]); i++) {
        if (values[i]) {
            struct curl_slist *next = curl_slist_append(task->headers, values[i]);
            if (!next) {
                return false;
            }
            task->headers = next;
        }
    }
    long remaining = 2000;
    if (task->phase == LEGACY_CLOSE) {
        remaining = 150;
    } else if (!modern) {
        uint64_t elapsed = (trace_now().mono_ns - task->trace.start.mono_ns) / 1000000;
        if (elapsed >= 2000) {
            return false;
        }
        remaining -= (long)elapsed;
    }
    if (task->deadline_ns && task->phase != LEGACY_CLOSE) {
        uint64_t now = trace_now().mono_ns;
        if (now >= task->deadline_ns) {
            return false;
        }
        uint64_t budget_ms = (task->deadline_ns - now + 999999) / 1000000;
        if (budget_ms < (uint64_t)remaining) {
            remaining = (long)budget_ms;
        }
        task->timeout_ms = (uint64_t)remaining;
    }
    CURL *easy = task->easy;
    bool isolate = task->handlers.isolate_business_connection && (modern || task->phase == LEGACY_CALL);
    if ((task->resolved_dns || isolate) && (curl_easy_setopt(easy, CURLOPT_FRESH_CONNECT, 1L) ||
        curl_easy_setopt(easy, CURLOPT_FORBID_REUSE, 1L))) {
        return false;
    }
    if (isolate && curl_easy_setopt(easy, CURLOPT_HTTP_VERSION, CURL_HTTP_VERSION_1_1)) {
        return false;
    }
    if (task->tls_name[0]) {
        char pin[MCP_UPSTREAM_TLS_NAME_MAX + MCP_UPSTREAM_IP_MAX + 16];
        bool address_v6 = strchr(address, ':') != NULL;
        snprintf(pin, sizeof(pin), "%s:%u:%s%s%s", host, task->port,
                 address_v6 ? "[" : "", address, address_v6 ? "]" : "");
        task->resolve = curl_slist_append(NULL, pin);
        if (!task->resolve || curl_easy_setopt(easy, CURLOPT_RESOLVE, task->resolve)) {
            return false;
        }
    }
    if (task->https && (!task->pool->ca.data || curl_easy_setopt(easy, CURLOPT_SSL_VERIFYPEER, 1L) ||
        curl_easy_setopt(easy, CURLOPT_SSL_VERIFYHOST, 2L) || curl_easy_setopt(easy, CURLOPT_CAPATH, NULL) ||
        curl_easy_setopt(easy, CURLOPT_SSLVERSION, CURL_SSLVERSION_TLSv1_2) ||
        curl_easy_setopt(easy, CURLOPT_CAINFO_BLOB, &task->pool->ca))) {
        return false;
    }
    if (task->phase == MODERN || task->phase == LEGACY_CALL) {
        if (task->fault.point == TRANSPORT_FAULT_CONNECT &&
            (curl_easy_setopt(easy, CURLOPT_FRESH_CONNECT, 1L) ||
             curl_easy_setopt(easy, CURLOPT_OPENSOCKETFUNCTION, fault_socket) ||
             curl_easy_setopt(easy, CURLOPT_OPENSOCKETDATA, task))) {
            return false;
        }
    }
    if ((task->trace.sink || task->phase == LEGACY_INITIALIZE || task->fault.point == TRANSPORT_FAULT_HEADERS) &&
        (curl_easy_setopt(easy, CURLOPT_HEADERFUNCTION, receive_headers) ||
         curl_easy_setopt(easy, CURLOPT_HEADERDATA, task))) {
        return false;
    }
    if ((task->phase == LEGACY_CLOSE ?
         curl_easy_setopt(easy, CURLOPT_CUSTOMREQUEST, "DELETE") :
         curl_easy_setopt(easy, CURLOPT_COPYPOSTFIELDS, payload))) {
        return false;
    }
    /* Keep the established read-ahead limit while libcurl switches pause state. */
    const curl_off_t max_receive_rate = 8 * 1024 * 1024;
    task->submitted = !curl_easy_setopt(easy, CURLOPT_URL, url) &&
           !curl_easy_setopt(easy, CURLOPT_PROTOCOLS_STR, scheme) &&
           !curl_easy_setopt(easy, CURLOPT_PROXY, "") &&
           !curl_easy_setopt(easy, CURLOPT_FOLLOWLOCATION, 0L) &&
           !curl_easy_setopt(easy, CURLOPT_NOSIGNAL, 1L) &&
           !curl_easy_setopt(easy, CURLOPT_CONNECTTIMEOUT_MS, remaining < 500L ? remaining : 500L) &&
           !curl_easy_setopt(easy, CURLOPT_TIMEOUT_MS, remaining) &&
           !curl_easy_setopt(easy, CURLOPT_MAX_RECV_SPEED_LARGE, max_receive_rate) &&
           !curl_easy_setopt(easy, CURLOPT_MAXFILESIZE_LARGE, (curl_off_t)SSE_STREAM_MAX) &&
           !curl_easy_setopt(easy, CURLOPT_HTTPHEADER, task->headers) &&
           !curl_easy_setopt(easy, CURLOPT_WRITEFUNCTION, collect) &&
           !curl_easy_setopt(easy, CURLOPT_WRITEDATA, task) &&
           !curl_easy_setopt(easy, CURLOPT_PRIVATE, task) &&
           curl_multi_add_handle(task->pool->multi, easy) == CURLM_OK;
    return task->submitted;
}

static bool next_legacy_transfer(struct upstream_task *task, enum outbound_phase next, const char *payload)
{
    curl_multi_remove_handle(task->pool->multi, task->easy);
    event_del(task->resume);
    account_paused(task);
    task->paused = false;
    curl_easy_reset(task->easy);
    curl_slist_free_all(task->headers);
    task->headers = NULL;
    curl_slist_free_all(task->resolve);
    task->resolve = NULL;
    evbuffer_drain(task->body, evbuffer_get_length(task->body));
    evbuffer_drain(task->sse.line, evbuffer_get_length(task->sse.line));
    evbuffer_drain(task->sse.data, evbuffer_get_length(task->sse.data));
    task->sse.after_cr = task->sse.has_data = false;
    json_object_put(task->final);
    task->final = NULL;
    task->received = 0;
    task->streaming = false;
    task->status = 0;
    task->submitted = task->curl_finished = task->headers_seen = task->body_seen = false;
    task->phase = next;
    return start_transfer(task, task->trace.method, NULL, payload);
}

static bool schedule_legacy_delete(struct upstream_task *task)
{
    struct upstream_pool *pool = task->pool;
    if (!task->session_confirmed || pool->cleanup_count >= LEGACY_CLEANUP_MAX ||
        !next_legacy_transfer(task, LEGACY_CLOSE, NULL)) {
        return false;
    }
    /* The pool owns this best-effort cleanup independently of the request. */
    task->trace.live = NULL;
    task->handlers = (struct upstream_handlers){0};
    task->fault = (struct transport_fault){0};
    task->context = NULL;
    free(task->legacy_payload);
    task->legacy_payload = NULL;
    task->cleanup_next = pool->cleanup;
    pool->cleanup = task;
    pool->cleanup_count++;
    return true;
}

static void finish_legacy_delete(struct upstream_task *task)
{
    struct upstream_pool *pool = task->pool;
    struct upstream_task **link = &pool->cleanup;
    while (*link != task) {
        link = &(*link)->cleanup_next;
    }
    *link = task->cleanup_next;
    pool->cleanup_count--;
    curl_multi_remove_handle(pool->multi, task->easy);
    destroy_task(task);
}

static void finish_negotiation(struct upstream_task *task, CURLcode code)
{
    long http = 0;
    curl_easy_getinfo(task->easy, CURLINFO_RESPONSE_CODE, &http);
    const char *reason = "legacy_upstream_negotiation_failed";
    if (code == CURLE_OK && task->phase == LEGACY_INITIALIZE && http == 200) {
        char *media = NULL;
        curl_easy_getinfo(task->easy, CURLINFO_CONTENT_TYPE, &media);
        json_object *message = task->streaming ? json_object_get(task->final) :
            mcp_json_media(media) ? mcp_parse(evbuffer_pullup(task->body, -1), evbuffer_get_length(task->body)) : NULL;
        json_object *result = mcp_field(message, "result", json_type_object);
        const char *wire = mcp_string(message, "jsonrpc", 3);
        const char *id = mcp_string(message, "id", 64);
        const char *rev = mcp_string(result, "protocolVersion", 32);
        json_object *caps = mcp_field(result, "capabilities", json_type_object);
        json_object *server = mcp_field(result, "serverInfo", json_type_object);
        json_object *error = NULL;
        bool allowed = wire && !strcmp(wire, "2.0") && id && !strcmp(id, task->init_id) &&
                       rev && !strcmp(rev, LEGACY_VERSION) && mcp_field(caps, "tools", json_type_object) &&
                       mcp_string(server, "name", 128) && mcp_string(server, "version", 64) &&
                       !json_object_object_get_ex(message, "error", &error);
        json_object_put(message);
        if (allowed && task->session_offered && !task->session[0]) {
            reason = "legacy_upstream_session_header_invalid";
        } else if (allowed) {
            task->session_confirmed = task->session_offered;
            if (next_legacy_transfer(task, LEGACY_NOTIFY,
                "{\"jsonrpc\":\"2.0\",\"method\":\"notifications/initialized\"}")) {
                return;
            }
        }
    } else if (code == CURLE_OK && task->phase == LEGACY_NOTIFY && http == 202 &&
               evbuffer_get_length(task->body) == 0 &&
               next_legacy_transfer(task, LEGACY_CALL, task->legacy_payload)) {
        return;
    }
    int status = code == CURLE_OPERATION_TIMEDOUT ? 504 : 502;
    json_object *data = json_object_new_object();
    json_object_object_add(data, "reason", json_object_new_string(reason));
    complete_task(task, status, mcp_error(task->id, -32603, "Legacy upstream unavailable", data), false);
}

static bool prepare_legacy_payload(struct upstream_task *task, json_object *root)
{
    json_object *copy = NULL;
    if (json_object_deep_copy(root, &copy, NULL) != 0) {
        return false;
    }
    json_object *meta = mcp_field(mcp_field(copy, "params", json_type_object), "_meta", json_type_object);
    if (meta) {
        json_object_object_del(meta, MCP_META_VERSION);
        json_object_object_del(meta, MCP_META_CAPS);
        json_object_object_del(meta, MCP_META_CLIENT);
        json_object_object_del(meta, "traceparent");
        json_object_object_del(meta, "tracestate");
        json_object_object_del(meta, "baggage");
    }
    const char *payload = json_object_to_json_string_ext(copy, JSON_C_TO_STRING_PLAIN);
    size_t length = strlen(payload) + 1;
    task->legacy_payload = malloc(length);
    if (task->legacy_payload) {
        memcpy(task->legacy_payload, payload, length);
    }
    json_object_put(copy);
    return task->legacy_payload != NULL;
}

struct upstream_task *upstream_submit(struct upstream_pool *pool, unsigned port,
                                     const char *method, const char *name, json_object *root,
                                     json_object *id, struct upstream_handlers handlers, void *context,
                                     const struct trace *parent, const struct route_binding *binding, bool legacy, bool https,
                                     uint64_t deadline_ns, struct transport_fault fault)
{
    const char *address = binding->dns_family ? upstream_dns_address(pool->dns, port) : binding->address;
    if (!address) {
        struct trace trace = trace_child(parent, trace_now());
        trace.method = !strcmp(method, "tools/list") ? "tools/list" : "tools/call";
        live_upstream(&trace, binding->server, 0, "dns_no_current_address", false);
        trace_finish(&trace, "mcp.upstream.request", 3, (struct trace_details){
            .upstream = binding->server, .transport_result = "dns_no_current_address",
            .transport_phase = "dns_admission", .curl_code = -1, .failed = true});
        return NULL;
    }
    struct upstream_task *task = calloc(1, sizeof(*task));
    if (!task) {
        return NULL;
    }
    task->trace = trace_child(parent, trace_now());
    task->trace.method = !strcmp(method, "tools/list") ? "tools/list" : "tools/call";
    task->upstream = binding->server;
    snprintf(task->address, sizeof(task->address), "%s", address);
    task->resolved_dns = binding->dns_family != 0;
    memcpy(task->tls_name, binding->tls_name, sizeof(task->tls_name));
    task->pool = pool;
    task->port = port;
    task->https = https;
    task->deadline_ns = deadline_ns;
    task->fault = fault;
    task->easy = curl_easy_init();
    task->body = evbuffer_new();
    task->sse.line = evbuffer_new();
    task->sse.data = evbuffer_new();
    task->resume = evtimer_new(pool->base, resume_ready, task);
    task->id = json_object_get(id);
    task->handlers = handlers;
    task->handlers.parameters = NULL;
    task->context = context;
    if (!task->easy || !task->resume || !task->body || !task->sse.line || !task->sse.data) {
        goto failed;
    }

    if (legacy) {
        task->phase = LEGACY_INITIALIZE;
        task->init_id = json_object_is_type(id, json_type_string) &&
            !strcmp(json_object_get_string(id), "mcpguard-init") ? "mcpguard-init-alt" : "mcpguard-init";
        char init[320];
        snprintf(init, sizeof(init), "{\"jsonrpc\":\"2.0\",\"id\":\"%s\",\"method\":\"initialize\","
                 "\"params\":{\"protocolVersion\":\"" LEGACY_VERSION "\",\"capabilities\":{},"
                 "\"clientInfo\":{\"name\":\"MCPGuard\",\"version\":\"2.0\"}}}", task->init_id);
        if (!prepare_legacy_payload(task, root) || !start_transfer(task, method, NULL, init)) {
            goto failed;
        }
    } else {
        if (binding->auth_env[0]) {
            const char *token = getenv(binding->auth_env);
            if (!https || !security_token_valid(token)) {
                goto failed;
            }
            char header[sizeof("Authorization: Bearer ") + 256];
            snprintf(header, sizeof(header), "Authorization: Bearer %s", token);
            task->headers = curl_slist_append(NULL, header);
            OPENSSL_cleanse(header, sizeof(header));
            if (!task->headers) {
                goto failed;
            }
        }
        for (size_t i = 0; handlers.parameters && i < handlers.parameters->count; i++) {
            const struct mcp_param_header *entry = &handlers.parameters->entries[i];
            if (entry->present) {
                char line[sizeof(entry->name) + sizeof(entry->value) + 2];
                /* A trailing semicolon tells libcurl to send an empty field. */
                snprintf(line, sizeof(line), "%s%s%s", entry->name, *entry->value ? ": " : ";", entry->value);
                struct curl_slist *next = curl_slist_append(task->headers, line);
                if (!next) {
                    goto failed;
                }
                task->headers = next;
            }
        }
        char carrier[56];
        bool tracing = trace_header(&task->trace, carrier);
        json_object *meta = mcp_field(mcp_field(root, "params", json_type_object), "_meta", json_type_object);
        if (meta) {
            json_object_object_del(meta, "tracestate");
            json_object_object_del(meta, "baggage");
            if (tracing) {
                json_object_object_add(meta, "traceparent", json_object_new_string(carrier));
            } else {
                json_object_object_del(meta, "traceparent");
            }
        }
        if (!start_transfer(task, method, name, json_object_to_json_string_ext(root, JSON_C_TO_STRING_PLAIN))) {
            goto failed;
        }
    }
    task->counted = true;
    if (++pool->stats->upstream > pool->stats->peak_upstream) {
        pool->stats->peak_upstream = pool->stats->upstream;
    }
    net_buffer_attach(&task->buffers[0], pool->stats, task->body, NET_UPSTREAM_BODY);
    net_buffer_attach(&task->buffers[1], pool->stats, task->sse.line, NET_SSE);
    net_buffer_attach(&task->buffers[2], pool->stats, task->sse.data, NET_SSE);
    return task;

failed:
    finish_upstream_trace(task, true, NULL);
    destroy_task(task);
    return NULL;
}
