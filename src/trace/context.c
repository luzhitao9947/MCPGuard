#define _POSIX_C_SOURCE 200809L
#include "fault.h"
#include "security.h"
#include "trace_sink.h"

#include <openssl/rand.h>
#include <stdio.h>
#include <string.h>
#include <time.h>

static uint64_t nanos(clockid_t clock)
{
    struct timespec now = {0};
    clock_gettime(clock, &now);
    return (uint64_t)now.tv_sec * UINT64_C(1000000000) + (uint64_t)now.tv_nsec;
}

struct trace_clock trace_now(void)
{
    return (struct trace_clock){nanos(CLOCK_REALTIME), nanos(CLOCK_MONOTONIC)};
}

static bool lower_hex(const char *value, size_t len)
{
    return strspn(value, "0123456789abcdef") >= len;
}

static bool parse_parent(struct trace *trace, const char *value)
{
    if (!value) {
        return false;
    }
    size_t n = strlen(value);
    if (n < 55 || value[2] != '-' || value[35] != '-' || value[52] != '-' ||
        !lower_hex(value, 2) || !strncmp(value, "ff", 2) ||
        (!strncmp(value, "00", 2) && n != 55) || (n > 55 && value[55] != '-') ||
        !lower_hex(value + 3, 32) || strspn(value + 3, "0") >= 32 ||
        !lower_hex(value + 36, 16) || strspn(value + 36, "0") >= 16 ||
        !lower_hex(value + 53, 2)) {
        return false;
    }
    memcpy(trace->trace_id, value + 3, 32);
    memcpy(trace->parent_id, value + 36, 16);
    trace->sampled = strchr("13579bdf", value[54]) != NULL;
    return true;
}

static void random_hex(char *out, int n)
{
    static const char digits[] = "0123456789abcdef";
    unsigned char bytes[16];
    if (RAND_bytes(bytes, n) != 1) {
        out[0] = '\0';
        return;
    }
    unsigned nonzero = 0;
    for (int i = 0; i < n; i++) {
        out[2 * i] = digits[bytes[i] >> 4];
        out[2 * i + 1] = digits[bytes[i] & 15];
        nonzero |= bytes[i];
    }
    out[2 * n] = '\0';
    if (!nonzero) {
        out[0] = '\0';
    }
}

struct trace trace_root(struct telemetry *sink, const char *incoming)
{
    struct trace trace = {.sink = sink, .start = trace_now(), .sampled = true};
    if (!parse_parent(&trace, incoming)) {
        random_hex(trace.trace_id, 16);
    }
    random_hex(trace.span_id, 8);
    if (trace.sampled && trace.span_id[0] && trace.trace_id[0]) {
        trace.group_id = telemetry_group_start(sink);
    }
    return trace;
}

void trace_adopt(struct trace *trace, const char *incoming)
{
    parse_parent(trace, incoming);
}

struct trace trace_child(const struct trace *parent, struct trace_clock start)
{
    struct trace trace = *parent;
    memcpy(trace.parent_id, parent->span_id, sizeof(trace.parent_id));
    trace.start = start;
    random_hex(trace.span_id, 8);
    return trace;
}

bool trace_header(const struct trace *trace, char header[56])
{
    if (!trace->trace_id[0] || !trace->span_id[0]) {
        return false;
    }
    return snprintf(header, 56, "00-%s-%s-%02x", trace->trace_id, trace->span_id,
                    trace->sampled ? 1u : 0u) == 55;
}

int64_t trace_error_code(json_object *message)
{
    return json_object_get_int64(mcp_field(mcp_field(message, "error", json_type_object),
                                          "code", json_type_int));
}

static void label(json_object *obj, const char *key, const char *value)
{
    if (value) {
        json_object_object_add(obj, key, json_object_new_string(value));
    }
}

void trace_finish(const struct trace *trace, const char *name, int kind, struct trace_details d)
{
    if (!trace->sink || !trace->span_id[0] || !trace->trace_id[0]) {
        return;
    }
    uint64_t end = nanos(CLOCK_MONOTONIC);
    uint64_t duration = end >= trace->start.mono_ns ? end - trace->start.mono_ns : 0;
    /* Classify the event before either attribute allocation or queue admission. */
    bool critical = d.failed || (!d.fault_rule && d.decision && !strcmp(d.decision, "DENY")) ||
                    ((kind == 2 || d.fault_rule) && d.fault_applied);
    json_object *a = json_object_new_object();
    if (!a) {
        telemetry_record(trace->sink, NULL, trace, name, kind, d.failed, critical, duration);
        return;
    }
    label(a, "mcp.method", trace->method);
    label(a, "mcpguard.instance.id", trace->instance_id);
    label(a, "mcpguard.config.version", trace->config_version[0] ? trace->config_version : NULL);
    label(a, "mcpguard.policy.version", trace->policy_version[0] ? trace->policy_version : NULL);
    label(a, "mcpguard.catalog.version", trace->catalog_version[0] ? trace->catalog_version : NULL);
    label(a, "mcpguard.fault_rule.version", trace->fault_rule_version[0] ? trace->fault_rule_version : NULL);
    label(a, "mcp.tool.name", trace->tool);
    label(a, "mcpguard.tool.effect", d.tool_effect);
    label(a, "mcpguard.operation.scope", d.logical_operation);
    label(a, "mcp.upstream.name", d.upstream);
    label(a, d.fault_rule ? "fault.outcome" : "mcp.security.decision", d.decision);
    label(a, "mcp.security.reason", d.reason);
    label(a, "fault.rule_id", d.fault_rule);
    if (d.fault_rule) {
        json_object_object_add(a, "fault.type", json_object_new_int(d.fault_type));
        json_object_object_add(a, "fault.value", json_object_new_int64(d.fault_value));
        label(a, "fault.injection_point", d.fault_point);
        label(a, "fault.selection_direction", d.fault_direction);
        if (d.fault_workflow) {
            static const char *const fields[FAULT_WORKFLOW_FIELDS] = {"fault.experiment_id",
                "fault.logical_task_id", "fault.logical_operation_id", "fault.workflow_step_id", "fault.attempt_id"};
            for (size_t i = 0; i < FAULT_WORKFLOW_FIELDS; i++) {
                label(a, fields[i], d.fault_workflow->values[i]);
            }
        }
        if (d.fault_point) {
            json_object_object_add(a, "fault.seed", json_object_new_uint64(d.fault_seed));
            json_object_object_add(a, "fault.sequence", json_object_new_uint64(d.fault_sequence));
            json_object_object_add(a, "fault.interrupted", json_object_new_boolean(d.interrupted));
        }
    }
    if (kind == 2 || d.fault_rule) {
        json_object_object_add(a, "fault.injected", json_object_new_boolean(d.fault_applied));
    }
    if (d.http_status) {
        json_object_object_add(a, "http.response.status_code", json_object_new_int(d.http_status));
    }
    if (d.rpc_code) {
        json_object_object_add(a, "mcp.error.code", json_object_new_int64(d.rpc_code));
    }
    if (kind != 1 || d.bytes) {
        json_object_object_add(a, "http.response.body.size", json_object_new_uint64(d.bytes));
    }
    if (kind == 3 || d.retries) {
        json_object_object_add(a, "mcp.retry.count", json_object_new_int64(d.retries));
    }
    if (d.first_byte_us) {
        json_object_object_add(a, "mcp.first_byte_us", json_object_new_uint64(d.first_byte_us));
    }
    if (d.transport_result) {
        label(a, "mcp.transport.result", d.transport_result);
        label(a, "mcp.transport.phase", d.transport_phase);
        label(a, "network.protocol.version", d.http_version);
        if (d.curl_code >= 0) {
            json_object_object_add(a, "mcp.transport.curl_code", json_object_new_int(d.curl_code));
        }
        json_object_object_add(a, "mcp.transport.submitted", json_object_new_boolean(d.transfer_submitted));
        json_object_object_add(a, "mcp.transport.response_headers", json_object_new_boolean(d.response_headers));
        json_object_object_add(a, "mcp.transport.response_body", json_object_new_boolean(d.response_body));
        json_object_object_add(a, "mcp.transport.uploaded_bytes", json_object_new_uint64(d.transport_uploaded_bytes));
        if (d.transport_connect_us) {
            json_object_object_add(a, "mcp.transport.connect_us", json_object_new_uint64(d.transport_connect_us));
        }
        if (d.upstream_tool_error) {
            json_object_object_add(a, "mcp.upstream.tool_error", json_object_new_boolean(true));
        }
        if (d.tcp_info) {
            json_object_object_add(a, "mcp.socket.rtt_us", json_object_new_uint64(d.tcp_rtt_us));
            json_object_object_add(a, "mcp.socket.retrans_total", json_object_new_uint64(d.tcp_total_retrans));
        }
    }
    if (trace->principal) {
        label(a, "mcp.client.id", trace->principal->id);
        label(a, "mcp.tenant.id", trace->principal->tenant);
        label(a, "mcpguard.authorization.generation", trace->principal->generation);
        json_object_object_add(a, "mcpguard.credential.generation", json_object_new_uint64(trace->principal->credential_generation));
    } else if (d.operation) {
        label(a, "mcp.client.id", d.client_id);
        label(a, "mcp.tenant.id", d.tenant_id);
    }
    if (d.operation) {
        label(a, "mcp.sink.operation", d.operation);
        label(a, "mcp.sink.destination", d.destination);
        label(a, "mcp.sink.data_scope", d.data_scope);
    }
    label(a, "mcp.tool.outcome", d.tool_outcome);
    if (d.upstream_timeout_ms) {
        json_object_object_add(a, "mcp.upstream.timeout_ms", json_object_new_uint64(d.upstream_timeout_ms));
    }
    if (d.stream_mode) {
        label(a, "mcp.stream.mode", d.stream_mode);
        label(a, "mcp.response.commit", d.response_commit);
        label(a, "mcp.response.termination", d.interrupted ? "interrupted" : "completed");
        json_object_object_add(a, "mcp.stream.events_released", json_object_new_uint64(d.stream_events));
        json_object_object_add(a, "mcp.stream.result_buffer_bytes", json_object_new_uint64(d.result_buffer_bytes));
    }
    telemetry_record(trace->sink, a, trace, name, kind, d.failed, critical, duration);
}
