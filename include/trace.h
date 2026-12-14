#ifndef MCPGUARD_TRACE_H
#define MCPGUARD_TRACE_H

#include "protocol.h"
#include "trace_spool.h"
#include <stdint.h>

struct telemetry;
struct fault_workflow;
struct security_principal;

struct trace_clock {
    uint64_t wall_ns;
    uint64_t mono_ns;
};

struct trace {
    struct telemetry *sink;
    struct live_call *live;
    const struct security_principal *principal;
    struct trace_clock start;
    uint64_t group_id;
    char trace_id[33];
    char span_id[17];
    char parent_id[17];
    bool sampled;
    const char *method;
    const char *tool;
    const char *instance_id;
    char config_version[33];
    char policy_version[33];
    char catalog_version[33];
    char fault_rule_version[33];
    int64_t local_rpc_error;
};

struct trace_details {
    const char *upstream;
    const char *decision;
    const char *reason;
    const char *fault_rule;
    const char *fault_point;
    const char *fault_direction;
    const struct fault_workflow *fault_workflow;
    uint64_t fault_seed;
    uint64_t fault_sequence;
    bool interrupted;
    const char *stream_mode;
    const char *tool_outcome;
    const char *tool_effect;
    const char *logical_operation;
    uint64_t upstream_timeout_ms;
    unsigned retries;
    const char *client_id;
    const char *tenant_id;
    const char *operation;
    const char *destination;
    const char *data_scope;
    const char *response_commit;
    uint64_t stream_events;
    uint64_t result_buffer_bytes;
    int fault_type;
    unsigned fault_value;
    bool fault_applied;
    int http_status;
    int64_t rpc_code;
    uint64_t bytes;
    uint64_t first_byte_us;
    const char *transport_result, *transport_phase;
    const char *http_version;
    uint64_t transport_connect_us, transport_uploaded_bytes;
    uint32_t tcp_rtt_us, tcp_total_retrans;
    int curl_code;
    bool transfer_submitted, response_headers, response_body, upstream_tool_error;
    bool tcp_info;
    bool failed;
};

struct telemetry *telemetry_open(void);
struct telemetry_health {
    uint64_t dropped, failed, queued, attempts, delivered, backoff_dropped, failed_batch_spans;
    uint64_t transport_failures, http_failures, reply_failures, init_failures;
    uint64_t retained, retained_pending, retained_delivered, retention_dropped;
    uint64_t context_retained, context_delivered;
    struct spool_health spool;
};
struct telemetry_health telemetry_health(const struct telemetry *sink);
void telemetry_close(struct telemetry *sink);
struct trace_clock trace_now(void);
struct trace trace_root(struct telemetry *sink, const char *incoming);
void trace_adopt(struct trace *trace, const char *incoming);
struct trace trace_child(const struct trace *parent, struct trace_clock start);
bool trace_header(const struct trace *trace, char header[56]);
void trace_finish(const struct trace *trace, const char *name, int kind, struct trace_details details);
int64_t trace_error_code(json_object *message);

#endif
