#define _POSIX_C_SOURCE 200809L
#include "trace_sink.h"
#include "groups.h"

#include <curl/curl.h>
#include <inttypes.h>
#include <limits.h>
#include <pthread.h>
#include <stdio.h>
#include <stdatomic.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#define QUEUE_SIZE 128
#define BATCH_SIZE 16
_Static_assert(BATCH_SIZE <= TRACE_SPOOL_INGEST_MAX, "all worker terminals must fit the spool ingest batch");
#define RETAINED_MAX 64
#define STAGED_MAX 32
#define PRODUCER_GROUPS 256U
#define BACKOFF_INITIAL_MS 100U
#define BACKOFF_LIMIT_MS 2000U
#define SPOOL_INTERVAL_NS UINT64_C(20000000)
#define SPOOL_PRUNE_NS UINT64_C(1000000000)

enum export_result { EXPORT_OK, EXPORT_TRANSPORT, EXPORT_HTTP, EXPORT_REPLY, EXPORT_BUDGET, EXPORT_RESULT_COUNT };
enum retention { RETAIN_OFF, RETAIN_CRITICAL, RETAIN_REQUEST, RETAIN_UNFILTERED };
enum span_attributes { SPAN_STRUCTURE, SPAN_FULL, SPAN_DIAGNOSTIC, SPAN_BOUNDARY, SPAN_DIAGNOSTIC_UPLOAD };

struct record {
    struct trace trace;
    json_object *attributes;
    const char *name;
    int kind;
    bool failed;
    uint64_t duration_ns;
    unsigned ordinal;
    bool terminal;
    bool critical;
    uint64_t queued_ns;
};

struct producer_group {
    uint64_t id;
    unsigned generated;
};

struct telemetry {
    pthread_t thread;
    pthread_mutex_t lock;
    pthread_cond_t wake;
    struct record queue[QUEUE_SIZE];
    size_t first;
    size_t count;
    bool stopping;
    FILE *audit;
    unsigned port, batch_wait_ms;
    uint64_t wire_remaining; /* Owned exclusively by the single sender. */
    enum retention retention;
    enum span_attributes spool_profile;
    bool spool_requested;
    bool critical_single;
    bool async_export;
    atomic_uint_fast64_t inflight_groups;
    const char *spool_path;
    unsigned spool_rows, spool_lifetime, spool_wire_groups;
    unsigned spool_database_kib, spool_payload_kib;
    atomic_uint_fast64_t spool_pending, spool_bytes, spool_dropped, spool_expired;
    atomic_uint_fast64_t spool_corrupt, spool_unknown, spool_partial, spool_errors;
    uint64_t next_group;
    struct producer_group groups[PRODUCER_GROUPS];
    atomic_uint_fast64_t spool_loss_spans[SPOOL_LOSS_COUNT], spool_producer_alloc, spool_producer_queue;
    atomic_uint_fast64_t critical_losses[SPOOL_LOSS_COUNT], critical_alloc, critical_queue;
    atomic_uint_fast64_t critical_generated, critical_accepted, critical_fallback;
    atomic_uint_fast64_t spool_stages[SPOOL_STAGE_COUNT];
    atomic_uint_fast64_t spool_generated, spool_accepted, spool_fallback, spool_group_buffered, spool_group_rejected;
    atomic_uint_fast64_t spool_staging_spans, spool_staging_bytes, spool_buffered_spans;
    atomic_uint_fast64_t spool_store_transactions, spool_store_us;
    atomic_uint_fast64_t spool_disk_peak, spool_database_peak, spool_journal_peak, spool_disk_full;
    atomic_uint_fast64_t dropped;
    atomic_uint_fast64_t queue_depth, attempts, delivered, backoff_dropped, failed_batch_spans;
    atomic_uint_fast64_t retained, retained_pending, retained_delivered, retention_dropped;
    atomic_uint_fast64_t context_retained, context_delivered;
    atomic_uint_fast64_t export_results[EXPORT_RESULT_COUNT];
    atomic_uint_fast64_t init_failures;
};

static void str_field(json_object *o, const char *key, const char *value)
{
    json_object_object_add(o, key, json_object_new_string(value));
}

static void number_string(json_object *o, const char *key, uint64_t value)
{
    char digits[32];
    snprintf(digits, sizeof(digits), "%" PRIu64, value);
    str_field(o, key, digits);
}

static json_object *attribute(const char *key, json_object *value)
{
    json_object *entry = json_object_new_object();
    json_object *typed = json_object_new_object();
    str_field(entry, "key", key);
    json_object_object_add(entry, "value", typed);
    enum json_type type = json_object_get_type(value);
    if (type == json_type_int) {
        str_field(typed, "intValue", json_object_get_string(value));
    } else {
        json_object_object_add(typed, type == json_type_boolean ? "boolValue" : "stringValue",
                               json_object_get(value));
    }
    return entry;
}

static const char *const *boundary_keys(const struct record *record)
{
    static const char *const upstream_failure[] = {
        "mcp.upstream.name", "mcp.transport.result", "mcp.transport.submitted", "mcp.transport.response_headers",
        "http.response.status_code", "mcp.upstream.tool_error", "mcp.transport.uploaded_bytes", "mcp.transport.phase", NULL
    };
    static const char *const upstream_success[] = {"mcp.upstream.name", "mcp.transport.result", NULL};
    static const char *const security[] = {"mcp.security.decision", "mcp.security.reason", "mcp.upstream.name", NULL};
    static const char *const terminal[] = {
        "http.response.status_code", "mcp.response.commit", "mcp.response.termination",
        "mcp.tool.outcome", "mcpguard.instance.id", NULL
    };
    if (record->terminal) {
        return terminal;
    }
    if (!strcmp(record->name, "mcp.upstream.request")) {
        return record->failed ? upstream_failure : upstream_success;
    }
    if (record->failed && (!strcmp(record->name, "mcp.security.inspect") ||
                           !strcmp(record->name, "mcp.security.sink"))) {
        return security;
    }
    return NULL;
}

static void diagnostic_attributes(json_object *span, const struct record *record, enum span_attributes profile)
{
    static const char *const diagnostic[] = {
        "mcp.upstream.name", "mcp.transport.result", "mcp.transport.phase", "http.response.status_code",
        "mcp.error.code", "mcp.security.decision", "mcp.security.reason", "mcp.response.commit",
        "mcp.response.termination", "mcp.tool.outcome", "mcp.transport.submitted",
        "mcp.transport.response_headers", "mcp.transport.response_body", "mcp.upstream.tool_error",
        "mcpguard.instance.id", "mcp.transport.uploaded_bytes", NULL
    };
    const char *const *keys = profile == SPAN_BOUNDARY ? boundary_keys(record) : diagnostic;
    if (!keys) {
        return;
    }
    json_object *fields = json_object_new_array();
    if (!fields) {
        return;
    }
    json_object_object_add(span, "attributes", fields);
    bool add_upload = profile == SPAN_DIAGNOSTIC_UPLOAD && record->failed &&
                      !strcmp(record->name, "mcp.upstream.request");
    for (size_t i = 0; keys[i]; i++) {
        if (keys == diagnostic && !add_upload && !strcmp(keys[i], "mcp.transport.uploaded_bytes")) {
            continue;
        }
        json_object *value;
        if (!json_object_object_get_ex(record->attributes, keys[i], &value)) {
            continue;
        }
        json_object *field = attribute(keys[i], value);
        if (!field || json_object_array_add(fields, field)) {
            json_object_put(field);
            break;
        }
        size_t bytes;
        if (!json_object_to_json_string_length(span, JSON_C_TO_STRING_PLAIN, &bytes) || bytes > TRACE_SPOOL_SPAN_BYTES) {
            json_object_array_del_idx(fields, json_object_array_length(fields) - 1, 1);
            break;
        }
    }
    if (!json_object_array_length(fields)) {
        json_object_object_del(span, "attributes");
    }
}

static json_object *span(const struct record *r, enum span_attributes profile)
{
    json_object *obj = json_object_new_object();
    if (!obj) {
        return NULL;
    }
    str_field(obj, "name", r->name);
    str_field(obj, "traceId", r->trace.trace_id);
    str_field(obj, "spanId", r->trace.span_id);
    if (r->trace.parent_id[0]) {
        str_field(obj, "parentSpanId", r->trace.parent_id);
    }
    json_object_object_add(obj, "kind", json_object_new_int(r->kind));
    json_object_object_add(obj, "flags", json_object_new_int(1));
    number_string(obj, "startTimeUnixNano", r->trace.start.wall_ns);
    number_string(obj, "endTimeUnixNano", r->trace.start.wall_ns + r->duration_ns);
    json_object *status = json_object_new_object();
    json_object_object_add(status, "code", json_object_new_int(r->failed ? 2 : 0));
    json_object_object_add(obj, "status", status);
    if (profile == SPAN_DIAGNOSTIC || profile == SPAN_BOUNDARY || profile == SPAN_DIAGNOSTIC_UPLOAD) {
        diagnostic_attributes(obj, r, profile);
    } else if (profile == SPAN_FULL) {
        json_object *a = json_object_new_array();
        json_object_object_foreach(r->attributes, key, value) {
            json_object_array_add(a, attribute(key, value));
        }
        json_object_object_add(obj, "attributes", a);
    }
    return obj;
}

static bool audit_line(FILE *file, const struct record *r)
{
    json_object *o = json_object_new_object();
    str_field(o, "event", r->name);
    str_field(o, "trace_id", r->trace.trace_id);
    str_field(o, "span_id", r->trace.span_id);
    if (r->trace.group_id) {
        number_string(o, "request_group_id", r->trace.group_id);
        json_object_object_add(o, "group_ordinal", json_object_new_int64(r->ordinal));
    }
    if (r->trace.parent_id[0]) {
        str_field(o, "parent_span_id", r->trace.parent_id);
    }
    number_string(o, "start_unix_ns", r->trace.start.wall_ns);
    json_object_object_add(o, "duration_us", json_object_new_uint64(r->duration_ns / 1000));
    json_object_object_add(o, "sampled", json_object_new_boolean(r->trace.sampled));
    json_object_object_add(o, "failed", json_object_new_boolean(r->failed));
    json_object_object_add(o, "attributes", json_object_get(r->attributes));
    bool ok = fprintf(file, "%s\n", json_object_to_json_string_ext(o, JSON_C_TO_STRING_PLAIN)) >= 0;
    json_object_put(o);
    return ok;
}

struct reply_buffer {
    char data[4096];
    size_t used;
};

static size_t receive_reply(char *data, size_t size, size_t count, void *context)
{
    struct reply_buffer *body = context;
    size_t bytes = size * count;
    if (bytes > sizeof(body->data) - body->used) {
        return 0;
    }
    memcpy(body->data + body->used, data, bytes);
    body->used += bytes;
    return bytes;
}

static enum export_result acknowledge(const struct reply_buffer *body, size_t sent, size_t *confirmed, bool *answered)
{
    json_object *response = mcp_parse(body->data, body->used);
    json_object *partial = NULL;
    bool valid = json_object_is_type(response, json_type_object);
    size_t rejected = 0;
    if (valid && json_object_object_get_ex(response, "partialSuccess", &partial)) {
        json_object *count = NULL;
        json_object *warning = NULL;
        valid = json_object_is_type(partial, json_type_object) &&
            (!json_object_object_get_ex(partial, "errorMessage", &warning) ||
             json_object_is_type(warning, json_type_string));
        if (valid && json_object_object_get_ex(partial, "rejectedSpans", &count)) {
            if (json_object_is_type(count, json_type_int)) {
                int64_t value = json_object_get_int64(count);
                valid = value >= 0 && (uint64_t)value <= sent;
                if (valid) {
                    rejected = (size_t)value;
                }
            } else {
                const char *value = mcp_string(partial, "rejectedSpans", 20);
                valid = value && *value;
                for (const char *digit = value; valid && *digit; digit++) {
                    if (*digit < '0' || *digit > '9') {
                        valid = false;
                    } else {
                        rejected = 10 * rejected + (size_t)(*digit - '0');
                        valid = rejected <= sent;
                    }
                }
            }
        }
    }
    json_object_put(response);
    if (valid) {
        *confirmed = sent - rejected;
    }
    *answered = valid;
    return valid && !rejected ? EXPORT_OK : EXPORT_REPLY;
}

static enum export_result post_spans(CURL *easy, struct telemetry *sink, json_object *spans, size_t sent,
                                     size_t *confirmed, bool *answered, uint64_t *body_bytes)
{
    if (!easy) {
        json_object_put(spans);
        return EXPORT_TRANSPORT;
    }
    json_object *envelope = json_object_new_object();
    json_object *resources = json_object_new_array();
    json_object *resource_spans = json_object_new_object();
    json_object *resource = json_object_new_object();
    json_object *attributes = json_object_new_array();
    json_object *service = json_object_new_string("mcpguard");
    json_object_array_add(attributes, attribute("service.name", service));
    json_object_put(service);
    json_object_object_add(resource, "attributes", attributes);
    json_object_object_add(resource_spans, "resource", resource);
    json_object *scopes = json_object_new_array();
    json_object *scope_spans = json_object_new_object();
    json_object *scope = json_object_new_object();
    str_field(scope, "name", "mcpguard.trace");
    json_object_object_add(scope_spans, "scope", scope);
    json_object_object_add(scope_spans, "spans", spans);
    json_object_array_add(scopes, scope_spans);
    json_object_object_add(resource_spans, "scopeSpans", scopes);
    json_object_array_add(resources, resource_spans);
    json_object_object_add(envelope, "resourceSpans", resources);
    size_t size = 0;
    const char *payload = json_object_to_json_string_length(envelope, JSON_C_TO_STRING_PLAIN, &size);
    if (!payload || size > sink->wire_remaining) {
        enum export_result reason = payload ? EXPORT_BUDGET : EXPORT_TRANSPORT;
        json_object_put(envelope);
        return reason;
    }
    /* Charge the whole envelope before libcurl, including refused or ambiguous POSTs. */
    sink->wire_remaining -= size;
    atomic_fetch_add_explicit(&sink->attempts, 1, memory_order_relaxed);
    char url[64];
    snprintf(url, sizeof(url), "http://127.0.0.1:%u/v1/traces", sink->port);
    struct curl_slist *headers = curl_slist_append(NULL, "Content-Type: application/json");
    struct reply_buffer body = {0};
    curl_easy_reset(easy);
    long status = 0;
    bool transferred = headers &&
        !curl_easy_setopt(easy, CURLOPT_URL, url) &&
        !curl_easy_setopt(easy, CURLOPT_PROTOCOLS_STR, "http") &&
        !curl_easy_setopt(easy, CURLOPT_PROXY, "") &&
        !curl_easy_setopt(easy, CURLOPT_FOLLOWLOCATION, 0L) &&
        /* A lost reply on a reused HTTP connection can cause libcurl to replay the POST. */
        !curl_easy_setopt(easy, CURLOPT_FORBID_REUSE, 1L) &&
        !curl_easy_setopt(easy, CURLOPT_NOSIGNAL, 1L) &&
        !curl_easy_setopt(easy, CURLOPT_CONNECTTIMEOUT_MS, 200L) &&
        !curl_easy_setopt(easy, CURLOPT_TIMEOUT_MS, 500L) &&
        !curl_easy_setopt(easy, CURLOPT_HTTPHEADER, headers) &&
        !curl_easy_setopt(easy, CURLOPT_POSTFIELDS, payload) &&
        !curl_easy_setopt(easy, CURLOPT_WRITEFUNCTION, receive_reply) &&
        !curl_easy_setopt(easy, CURLOPT_WRITEDATA, &body) &&
        curl_easy_perform(easy) == CURLE_OK &&
        curl_easy_getinfo(easy, CURLINFO_RESPONSE_CODE, &status) == CURLE_OK;
    enum export_result result = !transferred ? EXPORT_TRANSPORT : status == 200 ? EXPORT_OK : EXPORT_HTTP;
    if (result == EXPORT_OK) {
        result = acknowledge(&body, sent, confirmed, answered);
    }
    curl_off_t uploaded = 0;
    if (curl_easy_getinfo(easy, CURLINFO_SIZE_UPLOAD_T, &uploaded) == CURLE_OK && uploaded > 0) {
        *body_bytes = (uint64_t)uploaded;
    }
    curl_easy_reset(easy);
    curl_slist_free_all(headers);
    json_object_put(envelope);
    return result;
}

struct export_receipt {
    int64_t id;
    size_t sent, confirmed, critical, unclassified;
    uint64_t body_bytes, elapsed_ns;
    bool answered;
    enum export_result result;
};

/* A single committed claim may be on the wire. Only the spool worker touches SQLite. */
struct export_lane {
    struct telemetry *sink;
    CURL *easy;
    pthread_t thread;
    pthread_cond_t ready;
    bool closing, returned;
    struct spool_batch job;
    struct export_receipt receipt;
};

static struct export_receipt transmit(CURL *easy, struct telemetry *sink, struct spool_batch job)
{
    struct export_receipt receipt = {.id = job.id, .sent = json_object_array_length(job.spans),
                                     .critical = job.critical, .unclassified = job.unclassified};
    uint64_t started = trace_now().mono_ns;
    receipt.result = post_spans(easy, sink, job.spans, receipt.sent, &receipt.confirmed,
                                &receipt.answered, &receipt.body_bytes);
    receipt.elapsed_ns = trace_now().mono_ns - started;
    return receipt;
}

static void *export_worker(void *context)
{
    struct export_lane *lane = context;
    struct telemetry *sink = lane->sink;
    pthread_mutex_lock(&sink->lock);
    for (;;) {
        while (!lane->job.spans && !lane->closing) {
            pthread_cond_wait(&lane->ready, &sink->lock);
        }
        if (lane->closing) {
            pthread_mutex_unlock(&sink->lock);
            return NULL;
        }
        struct spool_batch job = lane->job;
        lane->job = (struct spool_batch){0};
        pthread_mutex_unlock(&sink->lock);
        struct export_receipt receipt = transmit(lane->easy, sink, job);
        pthread_mutex_lock(&sink->lock);
        lane->receipt = receipt;
        lane->returned = true;
        pthread_cond_signal(&sink->wake);
    }
}

struct export_backoff {
    uint64_t retry_at;
    unsigned delay_ms;
    bool logged;
};

static void delay_export(struct export_backoff *backoff)
{
    backoff->retry_at = trace_now().mono_ns + (uint64_t)backoff->delay_ms * 1000000;
    backoff->delay_ms = backoff->delay_ms > BACKOFF_LIMIT_MS / 2U ? BACKOFF_LIMIT_MS : backoff->delay_ms * 2U;
}

static void finish_export(struct telemetry *sink, struct trace_spool *spool,
                          const struct export_receipt *receipt, struct export_backoff *backoff)
{
    if (receipt->result == EXPORT_BUDGET) {
        if (receipt->id) {
            trace_spool_measure(spool, SPOOL_BUDGET_SPANS, receipt->sent);
            trace_spool_measure(spool, SPOOL_BUDGET_CRITICAL, receipt->critical);
            trace_spool_finish(spool, receipt->id, SPOOL_DROPPED, 0);
        } else {
            atomic_fetch_add_explicit(&sink->dropped, receipt->sent, memory_order_relaxed);
        }
        return;
    }
    if (receipt->id) {
        trace_spool_measure(spool, SPOOL_ATTEMPT_SPANS, receipt->sent);
        trace_spool_measure(spool, SPOOL_ATTEMPT_CRITICAL, receipt->critical);
        bool full = receipt->result == EXPORT_OK;
        trace_spool_measure(spool, full ? SPOOL_FULL_SPANS :
                            receipt->answered ? SPOOL_PARTIAL_SPANS : SPOOL_UNKNOWN_SPANS, receipt->sent);
        trace_spool_measure(spool, full ? SPOOL_FULL_CRITICAL :
                            receipt->answered ? SPOOL_PARTIAL_CRITICAL : SPOOL_UNKNOWN_CRITICAL, receipt->critical);
        if (!full && receipt->answered) {
            trace_spool_measure(spool, SPOOL_PARTIAL_CONFIRMED, receipt->confirmed);
        }
        /* Partial replies supply a count, never the rejected span identities. */
        size_t other = receipt->sent - receipt->critical;
        size_t possible = receipt->critical + receipt->unclassified;
        trace_spool_measure(spool, SPOOL_CONFIRMED_CRITICAL_MIN,
                            receipt->confirmed > other ? receipt->confirmed - other : 0);
        trace_spool_measure(spool, SPOOL_CONFIRMED_CRITICAL_MAX,
                            receipt->confirmed < possible ? receipt->confirmed : possible);
        trace_spool_measure(spool, SPOOL_EXPORT_NS, receipt->elapsed_ns);
        trace_spool_measure(spool, SPOOL_EXPORT_BODY_BYTES, receipt->body_bytes);
        uint64_t started = trace_now().mono_ns;
        trace_spool_finish(spool, receipt->id, receipt->result == EXPORT_OK ? SPOOL_CONFIRMED :
                           receipt->answered ? SPOOL_PARTIAL : SPOOL_UNKNOWN, receipt->confirmed);
        trace_spool_measure(spool, SPOOL_FINISH_NS, trace_now().mono_ns - started);
    }
    atomic_fetch_add_explicit(&sink->delivered, receipt->confirmed, memory_order_relaxed);
    atomic_fetch_add_explicit(&sink->export_results[receipt->result], 1, memory_order_relaxed);
    if (receipt->result == EXPORT_OK) {
        backoff->retry_at = 0;
        backoff->delay_ms = BACKOFF_INITIAL_MS;
    } else {
        atomic_fetch_add_explicit(&sink->failed_batch_spans, receipt->sent - receipt->confirmed, memory_order_relaxed);
        delay_export(backoff);
        if (!backoff->logged) {
            backoff->logged = true;
            fputs("telemetry=otlp_export_failed\n", stderr);
        }
    }
}

struct retained_span {
    json_object *span;
    bool important;
};

struct staged_span {
    struct retained_span item;
    char trace_id[33], owner[17];
};

struct reserve {
    struct retained_span pending[RETAINED_MAX];
    struct staged_span staged[STAGED_MAX];
    size_t first, count, stage_count;
};

static void retain(struct telemetry *sink, struct reserve *reserve, struct retained_span item)
{
    reserve->pending[(reserve->first + reserve->count++) % RETAINED_MAX] = item;
    atomic_fetch_add_explicit(item.important ? &sink->retained : &sink->context_retained, 1, memory_order_relaxed);
}

static void discard_staging(struct telemetry *sink, struct reserve *reserve)
{
    if (!reserve->stage_count) {
        return;
    }
    for (size_t i = 0; i < reserve->stage_count; i++) {
        json_object_put(reserve->staged[i].item.span);
    }
    atomic_fetch_add_explicit(&sink->backoff_dropped, reserve->stage_count, memory_order_relaxed);
    reserve->stage_count = 0;
}

static void stage_record(struct telemetry *sink, struct reserve *reserve, const struct record *record)
{
    bool completed = !strcmp(record->name, "mcp.gateway.receive");
    const char *owner = completed ? record->trace.span_id : record->trace.parent_id;
    if (!*owner) {
        atomic_fetch_add_explicit(&sink->backoff_dropped, 1, memory_order_relaxed);
        return;
    }
    if (reserve->stage_count == STAGED_MAX) {
        json_object_put(reserve->staged[0].item.span);
        memmove(reserve->staged, reserve->staged + 1, (STAGED_MAX - 1) * sizeof(reserve->staged[0]));
        reserve->stage_count--;
        atomic_fetch_add_explicit(&sink->backoff_dropped, 1, memory_order_relaxed);
    }
    struct staged_span *staged = &reserve->staged[reserve->stage_count++];
    *staged = (struct staged_span){.item = {span(record, sink->spool_profile), record->critical}};
    memcpy(staged->trace_id, record->trace.trace_id, sizeof(staged->trace_id));
    memcpy(staged->owner, owner, sizeof(staged->owner));
    if (!completed) {
        return;
    }
    bool match[STAGED_MAX], important = false;
    size_t group = 0;
    for (size_t i = 0; i < reserve->stage_count; i++) {
        struct staged_span *item = &reserve->staged[i];
        match[i] = !strcmp(item->trace_id, record->trace.trace_id) && !strcmp(item->owner, owner);
        group += match[i];
        important |= match[i] && item->item.important;
    }
    bool keep = important && group <= RETAINED_MAX - reserve->count;
    if (important && !keep) {
        atomic_fetch_add_explicit(&sink->retention_dropped, group, memory_order_relaxed);
    }
    size_t rest = 0;
    for (size_t i = 0; i < reserve->stage_count; i++) {
        struct staged_span *item = &reserve->staged[i];
        if (!match[i]) {
            reserve->staged[rest++] = *item;
        } else if (keep) {
            retain(sink, reserve, item->item);
        } else {
            json_object_put(item->item.span);
        }
    }
    if (!keep) {
        atomic_fetch_add_explicit(&sink->backoff_dropped, group, memory_order_relaxed);
    }
    reserve->stage_count = rest;
}

static void publish_spool_health(struct telemetry *sink, struct trace_spool *spool, const struct spool_groups *groups)
{
    struct spool_health health = trace_spool_health(spool);
    uint64_t inflight = atomic_load_explicit(&sink->inflight_groups, memory_order_relaxed);
    atomic_store_explicit(&sink->spool_pending, health.pending + inflight, memory_order_relaxed);
    atomic_store_explicit(&sink->spool_bytes, health.bytes, memory_order_relaxed);
    atomic_store_explicit(&sink->spool_dropped, health.dropped, memory_order_relaxed);
    atomic_store_explicit(&sink->spool_expired, health.expired, memory_order_relaxed);
    atomic_store_explicit(&sink->spool_corrupt, health.corrupt, memory_order_relaxed);
    atomic_store_explicit(&sink->spool_unknown, health.unknown, memory_order_relaxed);
    atomic_store_explicit(&sink->spool_partial, health.partial, memory_order_relaxed);
    atomic_store_explicit(&sink->spool_errors, health.errors, memory_order_relaxed);
    for (size_t i = 0; i < SPOOL_LOSS_COUNT; i++) {
        atomic_store_explicit(&sink->spool_loss_spans[i], health.loss_spans[i], memory_order_relaxed);
        atomic_store_explicit(&sink->critical_losses[i], health.critical_losses[i], memory_order_relaxed);
    }
    for (size_t i = 0; i < SPOOL_STAGE_COUNT; i++) {
        atomic_store_explicit(&sink->spool_stages[i], health.stages[i], memory_order_relaxed);
    }
    atomic_store_explicit(&sink->spool_buffered_spans, health.buffered_spans, memory_order_relaxed);
    atomic_store_explicit(&sink->spool_store_transactions, health.store_transactions, memory_order_relaxed);
    atomic_store_explicit(&sink->spool_store_us, health.store_us, memory_order_relaxed);
    atomic_store_explicit(&sink->spool_disk_peak, health.disk_peak, memory_order_relaxed);
    atomic_store_explicit(&sink->spool_database_peak, health.database_peak, memory_order_relaxed);
    atomic_store_explicit(&sink->spool_journal_peak, health.journal_peak, memory_order_relaxed);
    atomic_store_explicit(&sink->spool_disk_full, health.disk_full, memory_order_relaxed);
    atomic_store_explicit(&sink->spool_group_buffered, groups->buffered, memory_order_relaxed);
    atomic_store_explicit(&sink->spool_group_rejected, groups->rejected, memory_order_relaxed);
    atomic_store_explicit(&sink->spool_staging_spans, groups->spans, memory_order_relaxed);
    atomic_store_explicit(&sink->spool_staging_bytes, groups->bytes, memory_order_relaxed);
}

/* Called with the queue lock held. The condition wait releases it for producers. */
static void coalesce(struct telemetry *sink, uint64_t now)
{
    uint64_t due = now + (uint64_t)sink->batch_wait_ms * 1000000;
    struct timespec deadline = {(time_t)(due / 1000000000), (long)(due % 1000000000)};
    while (sink->count < BATCH_SIZE && !sink->stopping) {
        if (pthread_cond_timedwait(&sink->wake, &sink->lock, &deadline)) {
            break;
        }
    }
}

static void *worker(void *context)
{
    struct telemetry *sink = context;
    CURL *easy = NULL;
    struct trace_spool *spool = sink->spool_path ?
        trace_spool_open(sink->spool_path, sink->spool_rows, sink->spool_lifetime,
                         sink->spool_database_kib, sink->spool_payload_kib) : NULL;
    struct spool_groups groups = {0};
    if (spool) {
        publish_spool_health(sink, spool, &groups);
    } else if (sink->spool_path) {
        atomic_store_explicit(&sink->spool_errors, 1, memory_order_relaxed);
        fputs("telemetry=spool_open_failed\n", stderr);
    }
    struct export_lane lane = {.sink = sink};
    bool parallel = false, inflight = false;
    if (spool && sink->async_export) {
        if (pthread_cond_init(&lane.ready, NULL) == 0) {
            parallel = pthread_create(&lane.thread, NULL, export_worker, &lane) == 0;
            if (!parallel) {
                pthread_cond_destroy(&lane.ready);
            }
        }
        if (!parallel) {
            fputs("telemetry=export_worker_unavailable_using_sync\n", stderr);
        }
    }
    struct export_backoff schedule = {.delay_ms = BACKOFF_INITIAL_MS};
    uint64_t next_spool = 0;
    uint64_t next_prune = 0;
    struct reserve reserve = {0};
    for (;;) {
        struct record batch[BATCH_SIZE];
        size_t count = 0;
        pthread_mutex_lock(&sink->lock);
        while (!sink->count && !lane.returned && (!sink->stopping || inflight)) {
            if (sink->stopping) {
                /* A wire result is still outstanding. Shutdown must not spin on a past prune time. */
                pthread_cond_wait(&sink->wake, &sink->lock);
                continue;
            }
            bool can_send = reserve.count || (!spool && reserve.stage_count) ||
                            (spool && !inflight && trace_spool_health(spool).pending);
            bool can_prune = spool && (trace_spool_health(spool).bytes || groups.active);
            if (can_send || can_prune) {
                uint64_t due = schedule.retry_at > next_spool ? schedule.retry_at : next_spool;
                if (can_prune && (!can_send || next_prune < due)) {
                    due = next_prune;
                }
                if (trace_now().mono_ns >= due) {
                    break;
                }
                struct timespec deadline = {(time_t)(due / 1000000000), (long)(due % 1000000000)};
                pthread_cond_timedwait(&sink->wake, &sink->lock, &deadline);
            } else {
                pthread_cond_wait(&sink->wake, &sink->lock);
            }
        }
        if (lane.returned) {
            struct export_receipt receipt = lane.receipt;
            lane.returned = false;
            pthread_mutex_unlock(&sink->lock);
            finish_export(sink, spool, &receipt, &schedule);
            inflight = false;
            atomic_store_explicit(&sink->inflight_groups, 0, memory_order_relaxed);
            publish_spool_health(sink, spool, &groups);
            continue;
        }
        uint64_t now = trace_now().mono_ns;
        bool backoff = sink->port && now < schedule.retry_at;
        if (sink->batch_wait_ms && !spool && !backoff && !reserve.count && sink->count && !sink->stopping) {
            coalesce(sink, now);
        }
        bool stopping = sink->stopping;
        size_t take = easy && !backoff && !stopping ? (reserve.count < BATCH_SIZE ? reserve.count : BATCH_SIZE) : 0;
        while (sink->count && count < BATCH_SIZE - take) {
            batch[count++] = sink->queue[sink->first];
            sink->first = (sink->first + 1) % QUEUE_SIZE;
            sink->count--;
        }
        atomic_store_explicit(&sink->queue_depth, sink->count, memory_order_relaxed);
        pthread_mutex_unlock(&sink->lock);
        /* No network attempt is possible without a handle. Leave durable rows
         * unclaimed and retry initialization outside the producer mutex. */
        if (sink->port && !easy && !backoff && (!stopping || (!spool && count))) {
            easy = curl_easy_init();
            if (!easy) {
                atomic_fetch_add_explicit(&sink->init_failures, 1, memory_order_relaxed);
                delay_export(&schedule);
            }
        }
        backoff = backoff || (sink->port && !easy);
        if (!spool && (!backoff || stopping)) {
            discard_staging(sink, &reserve);
        }
        if (!count && !take && (!spool || (stopping && !inflight))) {
            if (stopping) {
                break;
            }
            continue;
        }
        json_object *spans = sink->port && !backoff && !spool ? json_object_new_array() : NULL;
        size_t sampled = 0, released = 0, released_critical = 0;
        if (spans) {
            while (released < take) {
                struct retained_span item = reserve.pending[reserve.first];
                if (json_object_array_add(spans, item.span) != 0) {
                    break;
                }
                reserve.first = (reserve.first + 1) % RETAINED_MAX;
                reserve.count--;
                released++;
                released_critical += item.important;
            }
        }
        if (take && !released && !count) {
            /* With no other work, discard one reserve entry instead of spinning on allocation failure. */
            json_object_put(reserve.pending[reserve.first].span);
            reserve.first = (reserve.first + 1) % RETAINED_MAX;
            reserve.count--;
            atomic_fetch_add_explicit(&sink->retention_dropped, 1, memory_order_relaxed);
        }
        struct spool_ingest items[BATCH_SIZE];
        size_t items_count = 0;
        for (size_t i = 0; i < count; i++) {
            const struct record *r = &batch[i];
            if (sink->audit && !audit_line(sink->audit, r)) {
                fputs("telemetry=audit_write_failed\n", stderr);
                fclose(sink->audit);
                sink->audit = NULL;
            }
            if (sink->port && r->trace.sampled) {
                sampled++;
                if (sink->spool_requested && !spool) {
                    atomic_fetch_add_explicit(&sink->spool_fallback, 1, memory_order_relaxed);
                    if (r->critical) {
                        atomic_fetch_add_explicit(&sink->critical_fallback, 1, memory_order_relaxed);
                    }
                }
                if (spool) {
                    trace_spool_measure(spool, SPOOL_PRODUCER_WAIT_NS, now - r->queued_ns);
                    uint64_t started = trace_now().mono_ns;
                    struct spool_ingest item = spool_group_record(&groups, spool, r->trace.group_id, started, r->ordinal,
                        r->terminal, r->critical, span(r, sink->spool_profile));
                    trace_spool_measure(spool, SPOOL_ASSEMBLY_NS, trace_now().mono_ns - started);
                    if (item.spans) {
                        items[items_count++] = item;
                    }
                    sampled--;
                } else if (spans) {
                    json_object_array_add(spans, span(r, sink->spool_profile));
                } else if (backoff && !stopping && sink->retention == RETAIN_REQUEST) {
                    stage_record(sink, &reserve, r);
                    sampled--;
                } else if (backoff && !stopping && (sink->retention == RETAIN_UNFILTERED ||
                           (sink->retention == RETAIN_CRITICAL && r->critical))) {
                    if (reserve.count < RETAINED_MAX) {
                        retain(sink, &reserve, (struct retained_span){span(r, sink->spool_profile), r->critical});
                        sampled--;
                    } else {
                        atomic_fetch_add_explicit(&sink->retention_dropped, 1, memory_order_relaxed);
                    }
                }
            }
            json_object_put(r->attributes);
        }
        if (items_count) {
            size_t stored = trace_spool_store_batch(spool, items, items_count);
            groups.buffered += stored;
            groups.rejected += items_count - stored;
            for (size_t i = 0; i < items_count; i++) {
                json_object_put(items[i].spans);
            }
        }
        if (sink->audit) {
            fflush(sink->audit);
        }
        atomic_store_explicit(&sink->retained_pending, reserve.count, memory_order_relaxed);
        struct spool_batch disk = {0};
        uint64_t prune_now = spool ? trace_now().mono_ns : 0;
        if (spool && !stopping && (trace_spool_health(spool).bytes || groups.active) && prune_now >= next_prune) {
            spool_groups_prune(&groups, spool, prune_now, false);
            if (trace_spool_health(spool).bytes) {
                trace_spool_prune(spool);
            }
            next_prune = prune_now + SPOOL_PRUNE_NS;
        }
        if (spool && !stopping && !inflight && !backoff && trace_now().mono_ns >= next_spool && trace_spool_health(spool).pending) {
            uint64_t started = trace_now().mono_ns;
            disk = trace_spool_claim_policy(spool, sink->spool_wire_groups, sink->critical_single);
            spans = disk.spans;
            uint64_t claimed = trace_now().mono_ns;
            trace_spool_measure(spool, SPOOL_CLAIM_NS, claimed - started);
            next_spool = claimed + SPOOL_INTERVAL_NS;
        }
        if (backoff) {
            atomic_fetch_add_explicit(&sink->backoff_dropped, sampled, memory_order_relaxed);
        } else if (spans && json_object_array_length(spans)) {
            if (parallel) {
                inflight = true;
                atomic_store_explicit(&sink->inflight_groups, disk.groups, memory_order_relaxed);
                pthread_mutex_lock(&sink->lock);
                lane.easy = easy;
                lane.job = disk;
                pthread_cond_signal(&lane.ready);
                pthread_mutex_unlock(&sink->lock);
            } else {
                disk.spans = spans;
                struct export_receipt receipt = transmit(easy, sink, disk);
                finish_export(sink, spool, &receipt, &schedule);
                if (receipt.result == EXPORT_OK) {
                    atomic_fetch_add_explicit(&sink->retained_delivered, released_critical, memory_order_relaxed);
                    atomic_fetch_add_explicit(&sink->context_delivered, released - released_critical, memory_order_relaxed);
                }
            }
        } else {
            if (sampled) {
                atomic_fetch_add_explicit(&sink->dropped, sampled, memory_order_relaxed);
            }
            json_object_put(spans);
        }
        if (spool) {
            publish_spool_health(sink, spool, &groups);
        }
    }
    if (parallel) {
        pthread_mutex_lock(&sink->lock);
        lane.closing = true;
        pthread_cond_signal(&lane.ready);
        pthread_mutex_unlock(&sink->lock);
        pthread_join(lane.thread, NULL);
        pthread_cond_destroy(&lane.ready);
    }
    discard_staging(sink, &reserve);
    if (spool) {
        spool_groups_prune(&groups, spool, trace_now().mono_ns, true);
        publish_spool_health(sink, spool, &groups);
    }
    trace_spool_close(spool);
    for (size_t i = 0; i < reserve.count; i++) {
        json_object_put(reserve.pending[(reserve.first + i) % RETAINED_MAX].span);
    }
    atomic_fetch_add_explicit(&sink->retention_dropped, reserve.count, memory_order_relaxed);
    atomic_store_explicit(&sink->retained_pending, 0, memory_order_relaxed);
    if (easy) {
        curl_easy_cleanup(easy);
    }
    return NULL;
}

static unsigned spool_limit(const char *name, unsigned fallback, unsigned maximum)
{
    const char *value = getenv(name);
    if (!value) {
        return fallback;
    }
    unsigned long number = strtoul(value, NULL, 10);
    return strspn(value, "0123456789") == strlen(value) && number && number <= maximum ? (unsigned)number : 0;
}

struct telemetry *telemetry_open(void)
{
    const char *path = getenv("MCPGUARD_TRACE_LOG");
    const char *port = getenv("MCPGUARD_OTLP_PORT");
    if ((!path || !*path) && (!port || !*port)) {
        return NULL;
    }
    struct telemetry *sink = calloc(1, sizeof(*sink));
    if (!sink) {
        return NULL;
    }
    atomic_init(&sink->dropped, 0);
    atomic_init(&sink->queue_depth, 0);
    atomic_init(&sink->attempts, 0);
    atomic_init(&sink->init_failures, 0);
    atomic_init(&sink->delivered, 0);
    atomic_init(&sink->backoff_dropped, 0);
    atomic_init(&sink->failed_batch_spans, 0);
    atomic_init(&sink->retained, 0);
    atomic_init(&sink->retained_pending, 0);
    atomic_init(&sink->retained_delivered, 0);
    atomic_init(&sink->retention_dropped, 0);
    atomic_init(&sink->context_retained, 0);
    atomic_init(&sink->context_delivered, 0);
    atomic_init(&sink->spool_pending, 0);
    atomic_init(&sink->inflight_groups, 0);
    atomic_init(&sink->spool_bytes, 0);
    atomic_init(&sink->spool_dropped, 0);
    atomic_init(&sink->spool_expired, 0);
    atomic_init(&sink->spool_corrupt, 0);
    atomic_init(&sink->spool_unknown, 0);
    atomic_init(&sink->spool_partial, 0);
    atomic_init(&sink->spool_errors, 0);
    for (size_t i = 0; i < SPOOL_LOSS_COUNT; i++) {
        atomic_init(&sink->spool_loss_spans[i], 0);
        atomic_init(&sink->critical_losses[i], 0);
    }
    for (size_t i = 0; i < SPOOL_STAGE_COUNT; i++) {
        atomic_init(&sink->spool_stages[i], 0);
    }
    atomic_init(&sink->spool_producer_alloc, 0);
    atomic_init(&sink->critical_alloc, 0);
    atomic_init(&sink->critical_queue, 0);
    atomic_init(&sink->critical_generated, 0);
    atomic_init(&sink->critical_accepted, 0);
    atomic_init(&sink->critical_fallback, 0);
    atomic_init(&sink->spool_producer_queue, 0);
    atomic_init(&sink->spool_generated, 0);
    atomic_init(&sink->spool_fallback, 0);
    atomic_init(&sink->spool_accepted, 0);
    atomic_init(&sink->spool_group_buffered, 0);
    atomic_init(&sink->spool_group_rejected, 0);
    atomic_init(&sink->spool_staging_spans, 0);
    atomic_init(&sink->spool_staging_bytes, 0);
    atomic_init(&sink->spool_buffered_spans, 0);
    atomic_init(&sink->spool_store_transactions, 0);
    atomic_init(&sink->spool_store_us, 0);
    atomic_init(&sink->spool_disk_peak, 0);
    atomic_init(&sink->spool_database_peak, 0);
    atomic_init(&sink->spool_journal_peak, 0);
    atomic_init(&sink->spool_disk_full, 0);
    const char *retention = getenv("MCPGUARD_OTLP_RETENTION");
    if (retention && !strcmp(retention, "critical")) {
        sink->retention = RETAIN_CRITICAL;
    } else if (retention && !strcmp(retention, "fault-trace")) {
        sink->retention = RETAIN_REQUEST;
    } else if (retention && !strcmp(retention, "unfiltered")) {
        sink->retention = RETAIN_UNFILTERED;
    } else if (retention && strcmp(retention, "off")) {
        fputs("telemetry=invalid_otlp_retention\n", stderr);
    }
    for (size_t i = 0; i < EXPORT_RESULT_COUNT; i++) {
        atomic_init(&sink->export_results[i], 0);
    }
    if (port && *port) {
        unsigned long number = strtoul(port, NULL, 10);
        if (strspn(port, "0123456789") == strlen(port) && number > 0 && number <= 65535) {
            sink->port = (unsigned)number;
        } else {
            fputs("telemetry=invalid_otlp_port\n", stderr);
        }
    }
    if (path && *path) {
        sink->audit = fopen(path, "a");
        if (!sink->audit) {
            fputs("telemetry=audit_open_failed\n", stderr);
        }
    }
    const char *spool_path = getenv("MCPGUARD_OTLP_SPOOL");
    const char *wire_bytes = getenv("MCPGUARD_OTLP_SPOOL_WIRE_BYTES");
    sink->wire_remaining = UINT64_MAX;
    if (wire_bytes) {
        sink->wire_remaining = spool_limit("MCPGUARD_OTLP_SPOOL_WIRE_BYTES", 0, UINT_MAX);
        if (!sink->wire_remaining && strcmp(wire_bytes, "0")) {
            fputs("telemetry=invalid_wire_budget_no_export\n", stderr);
        }
    }
    sink->spool_requested = spool_path && sink->port;
    const char *spool_profile = getenv("MCPGUARD_OTLP_SPOOL_PROFILE");
    if (spool_profile && !strcmp(spool_profile, "diagnostic")) {
        sink->spool_profile = SPAN_DIAGNOSTIC;
    } else if (spool_profile && !strcmp(spool_profile, "diagnostic-upload")) {
        sink->spool_profile = SPAN_DIAGNOSTIC_UPLOAD;
    } else if (spool_profile && !strcmp(spool_profile, "boundary")) {
        sink->spool_profile = SPAN_BOUNDARY;
    } else if (spool_profile && strcmp(spool_profile, "structure")) {
        fputs("telemetry=invalid_otlp_spool_profile\n", stderr);
    }
    /* An unavailable spool changes durability, never the configured field set. */
    if (!spool_path) {
        sink->spool_profile = SPAN_FULL;
    } else {
        const char *export_mode = getenv("MCPGUARD_OTLP_SPOOL_EXPORT");
        sink->async_export = export_mode && !strcmp(export_mode, "async");
        if (export_mode && !sink->async_export && strcmp(export_mode, "sync")) {
            fputs("telemetry=invalid_otlp_export_using_sync\n", stderr);
        }
        sink->spool_wire_groups = spool_limit("MCPGUARD_OTLP_SPOOL_WIRE_GROUPS", 1, TRACE_SPOOL_WIRE_GROUPS_MAX);
        const char *wire_policy = getenv("MCPGUARD_OTLP_SPOOL_WIRE_POLICY");
        if (wire_policy && !strcmp(wire_policy, "critical-single")) {
            sink->critical_single = true;
        } else if (wire_policy && strcmp(wire_policy, "fixed")) {
            fputs("telemetry=invalid_otlp_wire_policy\n", stderr);
            sink->spool_wire_groups = 1;
        }
        sink->spool_rows = spool_limit("MCPGUARD_OTLP_SPOOL_ROWS", 128, 128);
        sink->spool_lifetime = spool_limit("MCPGUARD_OTLP_SPOOL_TTL_S", 3600, 86400);
        sink->spool_database_kib = spool_limit("MCPGUARD_OTLP_SPOOL_DATABASE_KIB", 2048, 2048);
        sink->spool_payload_kib = spool_limit("MCPGUARD_OTLP_SPOOL_PAYLOAD_KIB", 512, 512);
        if (sink->port && *spool_path && sink->spool_rows && sink->spool_lifetime && sink->spool_wire_groups &&
            sink->spool_database_kib >= 64 && sink->spool_database_kib % 4 == 0 && sink->spool_payload_kib) {
            sink->spool_path = spool_path;
        } else {
            fputs("telemetry=invalid_otlp_spool\n", stderr);
            atomic_store_explicit(&sink->spool_errors, 1, memory_order_relaxed);
        }
    }
    const char *batch_wait = getenv("MCPGUARD_OTLP_BATCH_WAIT_MS");
    if (batch_wait && strcmp(batch_wait, "0")) {
        sink->batch_wait_ms = spool_limit("MCPGUARD_OTLP_BATCH_WAIT_MS", 0, 20);
        if (!sink->port || !sink->batch_wait_ms) {
            sink->batch_wait_ms = 0;
            fputs("telemetry=invalid_otlp_batch_wait\n", stderr);
        }
    }
    if ((sink->audit || sink->port) && !pthread_mutex_init(&sink->lock, NULL)) {
        pthread_condattr_t attr;
        bool ready = false;
        if (!pthread_condattr_init(&attr)) {
            ready = !pthread_condattr_setclock(&attr, CLOCK_MONOTONIC) && !pthread_cond_init(&sink->wake, &attr);
            pthread_condattr_destroy(&attr);
        }
        if (ready) {
            if (!pthread_create(&sink->thread, NULL, worker, sink)) {
                return sink;
            }
            pthread_cond_destroy(&sink->wake);
        }
        pthread_mutex_destroy(&sink->lock);
        fputs("telemetry=worker_start_failed\n", stderr);
    }
    if (sink->audit) {
        fclose(sink->audit);
    }
    free(sink);
    return NULL;
}

uint64_t telemetry_group_start(struct telemetry *sink)
{
    if (!sink || !sink->spool_path) {
        return 0;
    }
    uint64_t id = 0;
    pthread_mutex_lock(&sink->lock);
    for (size_t i = 0; sink->next_group < (UINT64_MAX >> 8) && i < PRODUCER_GROUPS; i++) {
        if (!sink->groups[i].id) {
            id = (++sink->next_group << 8) | i;
            sink->groups[i] = (struct producer_group){.id = id};
            break;
        }
    }
    pthread_mutex_unlock(&sink->lock);
    return id;
}

void telemetry_record(struct telemetry *sink, json_object *a, const struct trace *trace,
                      const char *name, int kind, bool failed, bool critical, uint64_t duration_ns)
{
    pthread_mutex_lock(&sink->lock);
    bool managed = sink->spool_requested && trace->sampled;
    bool terminal = !strcmp(name, "mcp.gateway.receive");
    unsigned ordinal = 0;
    if (trace->group_id) {
        struct producer_group *group = &sink->groups[trace->group_id % PRODUCER_GROUPS];
        if (group->id == trace->group_id) {
            if (managed && group->generated < UINT_MAX) {
                ordinal = ++group->generated;
            }
            if (terminal) {
                *group = (struct producer_group){0};
            }
        }
    }
    if (managed) {
        atomic_fetch_add_explicit(&sink->spool_generated, 1, memory_order_relaxed);
        if (critical) {
            atomic_fetch_add_explicit(&sink->critical_generated, 1, memory_order_relaxed);
        }
    }
    if (!a) {
        if (managed) {
            atomic_fetch_add_explicit(&sink->spool_producer_alloc, 1, memory_order_relaxed);
            if (critical) {
                atomic_fetch_add_explicit(&sink->critical_alloc, 1, memory_order_relaxed);
            }
        }
    } else if (sink->count == QUEUE_SIZE) {
        atomic_fetch_add_explicit(&sink->dropped, 1, memory_order_relaxed);
        if (managed) {
            atomic_fetch_add_explicit(&sink->spool_producer_queue, 1, memory_order_relaxed);
            if (critical) {
                atomic_fetch_add_explicit(&sink->critical_queue, 1, memory_order_relaxed);
            }
        }
    } else {
        size_t end = (sink->first + sink->count) % QUEUE_SIZE;
        sink->queue[end] = (struct record){*trace, a, name, kind, failed, duration_ns, ordinal, terminal, critical,
                                           managed ? trace_now().mono_ns : 0};
        sink->queue[end].trace.live = NULL;  /* Never hand reactor-owned observations to the sink. */
        sink->count++;
        if (managed) {
            atomic_fetch_add_explicit(&sink->spool_accepted, 1, memory_order_relaxed);
            if (critical) {
                atomic_fetch_add_explicit(&sink->critical_accepted, 1, memory_order_relaxed);
            }
        }
        atomic_store_explicit(&sink->queue_depth, sink->count, memory_order_relaxed);
        a = NULL;
        pthread_cond_signal(&sink->wake);
    }
    pthread_mutex_unlock(&sink->lock);
    json_object_put(a);
}

struct telemetry_health telemetry_health(const struct telemetry *sink)
{
    struct telemetry_health health = {0};
    if (sink) {
        health.dropped = atomic_load_explicit(&sink->dropped, memory_order_relaxed);
        health.queued = atomic_load_explicit(&sink->queue_depth, memory_order_relaxed);
        health.attempts = atomic_load_explicit(&sink->attempts, memory_order_relaxed);
        health.init_failures = atomic_load_explicit(&sink->init_failures, memory_order_relaxed);
        health.delivered = atomic_load_explicit(&sink->delivered, memory_order_relaxed);
        health.backoff_dropped = atomic_load_explicit(&sink->backoff_dropped, memory_order_relaxed);
        health.failed_batch_spans = atomic_load_explicit(&sink->failed_batch_spans, memory_order_relaxed);
        health.retained = atomic_load_explicit(&sink->retained, memory_order_relaxed);
        health.retained_pending = atomic_load_explicit(&sink->retained_pending, memory_order_relaxed);
        health.retained_delivered = atomic_load_explicit(&sink->retained_delivered, memory_order_relaxed);
        health.retention_dropped = atomic_load_explicit(&sink->retention_dropped, memory_order_relaxed);
        health.context_retained = atomic_load_explicit(&sink->context_retained, memory_order_relaxed);
        health.context_delivered = atomic_load_explicit(&sink->context_delivered, memory_order_relaxed);
        health.transport_failures = atomic_load_explicit(&sink->export_results[EXPORT_TRANSPORT], memory_order_relaxed);
        health.http_failures = atomic_load_explicit(&sink->export_results[EXPORT_HTTP], memory_order_relaxed);
        health.reply_failures = atomic_load_explicit(&sink->export_results[EXPORT_REPLY], memory_order_relaxed);
        health.failed = health.transport_failures + health.http_failures + health.reply_failures;
        health.spool = (struct spool_health){
            .pending = atomic_load_explicit(&sink->spool_pending, memory_order_relaxed),
            .inflight_groups = atomic_load_explicit(&sink->inflight_groups, memory_order_relaxed),
            .bytes = atomic_load_explicit(&sink->spool_bytes, memory_order_relaxed),
            .dropped = atomic_load_explicit(&sink->spool_dropped, memory_order_relaxed),
            .expired = atomic_load_explicit(&sink->spool_expired, memory_order_relaxed),
            .corrupt = atomic_load_explicit(&sink->spool_corrupt, memory_order_relaxed),
            .unknown = atomic_load_explicit(&sink->spool_unknown, memory_order_relaxed),
            .partial = atomic_load_explicit(&sink->spool_partial, memory_order_relaxed),
            .errors = atomic_load_explicit(&sink->spool_errors, memory_order_relaxed),
            .generated = atomic_load_explicit(&sink->spool_generated, memory_order_relaxed),
            .generated_critical = atomic_load_explicit(&sink->critical_generated, memory_order_relaxed),
            .accepted_critical = atomic_load_explicit(&sink->critical_accepted, memory_order_relaxed),
            .fallback_critical = atomic_load_explicit(&sink->critical_fallback, memory_order_relaxed),
            .fallback_spans = atomic_load_explicit(&sink->spool_fallback, memory_order_relaxed),
            .producer_accepted = atomic_load_explicit(&sink->spool_accepted, memory_order_relaxed),
            .group_buffered = atomic_load_explicit(&sink->spool_group_buffered, memory_order_relaxed),
            .group_rejected = atomic_load_explicit(&sink->spool_group_rejected, memory_order_relaxed),
            .staging_spans = atomic_load_explicit(&sink->spool_staging_spans, memory_order_relaxed),
            .staging_bytes = atomic_load_explicit(&sink->spool_staging_bytes, memory_order_relaxed),
            .buffered_spans = atomic_load_explicit(&sink->spool_buffered_spans, memory_order_relaxed),
            .store_transactions = atomic_load_explicit(&sink->spool_store_transactions, memory_order_relaxed),
            .store_us = atomic_load_explicit(&sink->spool_store_us, memory_order_relaxed),
            .disk_peak = atomic_load_explicit(&sink->spool_disk_peak, memory_order_relaxed),
            .database_peak = atomic_load_explicit(&sink->spool_database_peak, memory_order_relaxed),
            .journal_peak = atomic_load_explicit(&sink->spool_journal_peak, memory_order_relaxed),
            .disk_full = atomic_load_explicit(&sink->spool_disk_full, memory_order_relaxed),
        };
        for (size_t i = 0; i < SPOOL_LOSS_COUNT; i++) {
            health.spool.loss_spans[i] = atomic_load_explicit(&sink->spool_loss_spans[i], memory_order_relaxed);
            health.spool.critical_losses[i] = atomic_load_explicit(&sink->critical_losses[i], memory_order_relaxed);
        }
        for (size_t i = 0; i < SPOOL_STAGE_COUNT; i++) {
            health.spool.stages[i] = atomic_load_explicit(&sink->spool_stages[i], memory_order_relaxed);
        }
        health.spool.loss_spans[SPOOL_LOSS_PRODUCER_QUEUE] +=
            atomic_load_explicit(&sink->spool_producer_queue, memory_order_relaxed);
        health.spool.producer_alloc_failed = atomic_load_explicit(&sink->spool_producer_alloc, memory_order_relaxed);
        health.spool.critical_losses[SPOOL_LOSS_PRODUCER_QUEUE] += atomic_load_explicit(&sink->critical_queue, memory_order_relaxed);
        health.spool.critical_alloc = atomic_load_explicit(&sink->critical_alloc, memory_order_relaxed);
        health.spool.critical_losses[SPOOL_LOSS_ALLOC] += health.spool.critical_alloc;
        health.spool.loss_spans[SPOOL_LOSS_ALLOC] += health.spool.producer_alloc_failed;
    }
    return health;
}

void telemetry_close(struct telemetry *sink)
{
    if (!sink) {
        return;
    }
    pthread_mutex_lock(&sink->lock);
    sink->stopping = true;
    pthread_cond_signal(&sink->wake);
    pthread_mutex_unlock(&sink->lock);
    pthread_join(sink->thread, NULL);
    if (sink->audit) {
        fclose(sink->audit);
    }
    struct telemetry_health health = telemetry_health(sink);
    fprintf(stderr, "telemetry=summary queue_dropped=%" PRIu64 " export_failures=%" PRIu64
                    " otlp_backoff_dropped=%" PRIu64 "\n", health.dropped, health.failed, health.backoff_dropped);
    pthread_cond_destroy(&sink->wake);
    pthread_mutex_destroy(&sink->lock);
    free(sink);
}
