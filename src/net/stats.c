#include "proxy.h"

#include <inttypes.h>

static const char *const names[NET_REASON_COUNT] = {
    [NET_GLOBAL_LIMIT] = "gateway_global_limit",
    [NET_UPSTREAM_LIMIT] = "gateway_upstream_limit",
    [NET_QUEUE_FULL] = "gateway_queue_full",
    [NET_QUEUE_TIMEOUT] = "gateway_queue_timeout",
    [NET_DEADLINE] = "gateway_request_deadline",
    [NET_UPSTREAM_503] = "upstream_http_503",
    [NET_FAULT_503] = "fault_injected_503",
    [NET_UPSTREAM_TIMEOUT] = "upstream_timeout",
    [NET_UPSTREAM_FAILURE] = "upstream_failure",
    [NET_CIRCUIT_OPEN] = "gateway_upstream_circuit_open",
    [NET_INTERNAL] = "gateway_internal_resource",
    [NET_PRINCIPAL_LIMIT] = "gateway_principal_limit",
    [NET_TENANT_LIMIT] = "gateway_tenant_limit",
};

static const char *const buffers[NET_BUFFER_COUNT] = {"request", "upstream_body", "sse", "downstream"};

void net_response_reason(struct net_stats *stats, struct evhttp_request *request,
                         enum net_reason reason)
{
    if (reason != NET_OK) {
        stats->reasons[reason]++;
        evhttp_add_header(evhttp_request_get_output_headers(request), "Mcpguard-Reason", names[reason]);
    }
}

static void observe(struct net_buffer *watch, size_t length)
{
    struct net_stats *stats = watch->stats;
    enum net_buffer_kind kind = watch->kind;
    stats->bytes[kind] = stats->bytes[kind] - watch->bytes + length;
    watch->bytes = length;
    if (stats->bytes[kind] > stats->peaks[kind]) {
        stats->peaks[kind] = stats->bytes[kind];
    }
    size_t sum = 0;
    for (unsigned i = 0; i < NET_BUFFER_COUNT; i++) {
        sum += stats->bytes[i];
    }
    if (sum > stats->peak_total) {
        stats->peak_total = sum;
    }
}

static void changed(struct evbuffer *buffer, const struct evbuffer_cb_info *change, void *argument)
{
    (void)change;
    observe(argument, evbuffer_get_length(buffer));
}

void net_buffer_attach(struct net_buffer *watch, struct net_stats *stats,
                       struct evbuffer *buffer, enum net_buffer_kind kind)
{
    watch->callback = evbuffer_add_cb(buffer, changed, watch);
    if (watch->callback) {
        watch->buffer = buffer;
        watch->stats = stats;
        watch->kind = kind;
        observe(watch, evbuffer_get_length(buffer));
    }
}

void net_buffer_detach(struct net_buffer *watch)
{
    if (watch->callback) {
        evbuffer_remove_cb_entry(watch->buffer, watch->callback);
        observe(watch, 0);
        watch->callback = NULL;
    }
}

void net_metrics_reply(struct evhttp_request *request, const struct proxy *proxy)
{
    const struct net_stats *s = &proxy->stats;
    const struct route_config *routing = proxy->routing;
    struct evbuffer *out = evbuffer_new();
    if (!out) {
        evhttp_send_error(request, 500, NULL);
        return;
    }
    evbuffer_add_printf(out,
        "mcpguard_proxy_request_contexts %u\n"
        "mcpguard_proxy_finished_total %" PRIu64 "\n",
        proxy->count, s->finished);
    evbuffer_add_printf(out,
        "mcpguard_proxy_offered_total %" PRIu64 "\n"
        "mcpguard_proxy_admitted_total %" PRIu64 "\n"
        "mcpguard_catalog_cache_hits_total %" PRIu64 "\n"
        "mcpguard_proxy_active_requests %u\n"
        "mcpguard_proxy_active_peak %u\n"
        "mcpguard_proxy_queued_requests %u\n"
        "mcpguard_proxy_queued_peak %u\n"
        "mcpguard_proxy_queued_total %" PRIu64 "\n"
        "mcpguard_proxy_queue_wait_us_total %" PRIu64 "\n"
        "mcpguard_proxy_cancelled_total %" PRIu64 "\n"
        "mcpguard_proxy_queue_cancelled_total %" PRIu64 "\n"
        "mcpguard_upstream_requests %u\n"
        "mcpguard_upstream_requests_peak %u\n"
        "mcpguard_upstream_handle_us_total %" PRIu64 "\n"
        "mcpguard_backpressure_total %" PRIu64 "\n"
        "mcpguard_backpressure_us_total %" PRIu64 "\n"
        "mcpguard_app_buffer_peak_bytes %zu\n"
        "mcpguard_reactor_timer_lag_peak_us %" PRIu64 "\n",
        s->offered, s->admitted, s->catalog_cache_hits, s->active, s->peak_active, s->queued,
        s->peak_queued, s->queued_total, s->queue_wait_us, s->cancelled, s->queued_cancelled, s->upstream,
        s->peak_upstream, s->upstream_handle_us, s->backpressure_total, s->backpressure_us,
        s->peak_total, s->reactor_lag_us);
    evbuffer_add_printf(out,
        "mcpguard_route_snapshot_total{outcome=\"published\"} %" PRIu64 "\n"
        "mcpguard_route_snapshot_total{outcome=\"rejected\"} %" PRIu64 "\n"
        "mcpguard_route_snapshot_total{outcome=\"skipped\"} %" PRIu64 "\n",
        s->snapshot_published, s->snapshot_rejected, s->snapshot_skipped);
    evbuffer_add_printf(out,
        "mcpguard_revocation_total{outcome=\"published\"} %" PRIu64 "\n"
        "mcpguard_revocation_total{outcome=\"rejected\"} %" PRIu64 "\n",
        s->revocation_published, s->revocation_rejected);
    evbuffer_add_printf(out,
        "mcpguard_pin_worker_pending %zu\n"
        "mcpguard_pin_worker_completed_total %" PRIu64 "\n"
        "mcpguard_pin_worker_queue_us_total %" PRIu64 "\n"
        "mcpguard_pin_worker_work_us_total %" PRIu64 "\n"
        "mcpguard_pin_worker_unavailable_total %" PRIu64 "\n",
        s->approval_pending, s->approval_completed, s->approval_queue_us, s->approval_work_us, s->approval_unavailable);
    struct telemetry_health telemetry = telemetry_health(proxy->telemetry);
    evbuffer_add_printf(out,
        "mcpguard_request_duration_us_count %" PRIu64 "\n"
        "mcpguard_request_duration_us_sum %" PRIu64 "\n"
        "mcpguard_upstream_duration_us_count %" PRIu64 "\n"
        "mcpguard_upstream_duration_us_sum %" PRIu64 "\n"
        "mcpguard_queue_duration_us_count %" PRIu64 "\n"
        "mcpguard_queue_duration_us_sum %" PRIu64 "\n"
        "mcpguard_security_decisions_total{decision=\"allow\"} %" PRIu64 "\n"
        "mcpguard_security_decisions_total{decision=\"deny\"} %" PRIu64 "\n"
        "mcpguard_fault_injected_total %" PRIu64 "\n"
        "mcpguard_retries_total %" PRIu64 "\n"
        "mcpguard_telemetry_dropped_total %" PRIu64 "\n"
        "mcpguard_telemetry_export_failure_total %" PRIu64 "\n"
        "mcpguard_telemetry_queue_depth %" PRIu64 "\n"
        "mcpguard_telemetry_export_attempt_total %" PRIu64 "\n"
        "mcpguard_telemetry_export_init_failures_total %" PRIu64 "\n"
        "mcpguard_telemetry_export_spans_delivered_total %" PRIu64 "\n"
        "mcpguard_telemetry_backoff_spans_dropped_total %" PRIu64 "\n"
        "mcpguard_telemetry_failed_batch_spans_total %" PRIu64 "\n"
        "mcpguard_telemetry_export_error_total{reason=\"transport\"} %" PRIu64 "\n"
        "mcpguard_telemetry_export_error_total{reason=\"http\"} %" PRIu64 "\n"
        "mcpguard_telemetry_export_error_total{reason=\"reply\"} %" PRIu64 "\n",
        s->finished, s->request_us, s->upstream_completed, s->upstream_handle_us,
        s->queue_completed, s->queue_wait_us, s->security_allowed, s->security_denied,
        s->fault_applied, s->retries, telemetry.dropped, telemetry.failed, telemetry.queued, telemetry.attempts,
        telemetry.init_failures, telemetry.delivered, telemetry.backoff_dropped, telemetry.failed_batch_spans,
        telemetry.transport_failures, telemetry.http_failures, telemetry.reply_failures);
    evbuffer_add_printf(out,
        "mcpguard_telemetry_critical_retained_total %" PRIu64 "\n"
        "mcpguard_telemetry_critical_pending %" PRIu64 "\n"
        "mcpguard_telemetry_critical_delivered_total %" PRIu64 "\n"
        "mcpguard_telemetry_critical_retention_drops_total %" PRIu64 "\n"
        "mcpguard_telemetry_context_retained_total %" PRIu64 "\n"
        "mcpguard_telemetry_context_delivered_total %" PRIu64 "\n",
        telemetry.retained, telemetry.retained_pending, telemetry.retained_delivered, telemetry.retention_dropped,
        telemetry.context_retained, telemetry.context_delivered);
    evbuffer_add_printf(out,
        "mcpguard_telemetry_spool_pending %" PRIu64 "\n"
        "mcpguard_telemetry_spool_inflight_groups %" PRIu64 "\n"
        "mcpguard_telemetry_spool_payload_bytes %" PRIu64 "\n"
        "mcpguard_telemetry_spool_dropped_spans_total %" PRIu64 "\n"
        "mcpguard_telemetry_spool_expired_batches_total %" PRIu64 "\n"
        "mcpguard_telemetry_spool_corrupt_batches_total %" PRIu64 "\n"
        "mcpguard_telemetry_spool_unknown_batches_total %" PRIu64 "\n"
        "mcpguard_telemetry_spool_partial_batches_total %" PRIu64 "\n"
        "mcpguard_telemetry_spool_errors_total %" PRIu64 "\n",
        telemetry.spool.pending, telemetry.spool.inflight_groups, telemetry.spool.bytes, telemetry.spool.dropped, telemetry.spool.expired,
        telemetry.spool.corrupt, telemetry.spool.unknown, telemetry.spool.partial, telemetry.spool.errors);
    evbuffer_add_printf(out,
        "mcpguard_telemetry_spool_generated_spans_total %" PRIu64 "\n"
        "mcpguard_telemetry_spool_fallback_spans_total %" PRIu64 "\n"
        "mcpguard_telemetry_spool_producer_accepted_spans_total %" PRIu64 "\n"
        "mcpguard_telemetry_spool_producer_alloc_failed_spans_total %" PRIu64 "\n"
        "mcpguard_telemetry_spool_buffered_spans_total %" PRIu64 "\n"
        "mcpguard_telemetry_spool_groups_total{outcome=\"buffered\"} %" PRIu64 "\n"
        "mcpguard_telemetry_spool_groups_total{outcome=\"rejected\"} %" PRIu64 "\n"
        "mcpguard_telemetry_spool_staging_spans %" PRIu64 "\n"
        "mcpguard_telemetry_spool_staging_bytes %" PRIu64 "\n"
        "mcpguard_telemetry_spool_store_transactions_total %" PRIu64 "\n"
        "mcpguard_telemetry_spool_store_us_total %" PRIu64 "\n"
        "mcpguard_telemetry_spool_database_peak_bytes %" PRIu64 "\n"
        "mcpguard_telemetry_spool_journal_peak_bytes %" PRIu64 "\n"
        "mcpguard_telemetry_spool_disk_peak_bytes %" PRIu64 "\n"
        "mcpguard_telemetry_spool_disk_full_transactions_total %" PRIu64 "\n",
        telemetry.spool.generated, telemetry.spool.fallback_spans, telemetry.spool.producer_accepted,
        telemetry.spool.producer_alloc_failed,
        telemetry.spool.buffered_spans, telemetry.spool.group_buffered, telemetry.spool.group_rejected,
        telemetry.spool.staging_spans, telemetry.spool.staging_bytes,
        telemetry.spool.store_transactions, telemetry.spool.store_us,
        telemetry.spool.database_peak, telemetry.spool.journal_peak, telemetry.spool.disk_peak, telemetry.spool.disk_full);
    evbuffer_add_printf(out,
        "mcpguard_telemetry_spool_generated_critical_spans_total %" PRIu64 "\n"
        "mcpguard_telemetry_spool_accepted_critical_spans_total %" PRIu64 "\n"
        "mcpguard_telemetry_spool_producer_alloc_failed_critical_spans_total %" PRIu64 "\n"
        "mcpguard_telemetry_spool_fallback_critical_spans_total %" PRIu64 "\n",
        telemetry.spool.generated_critical, telemetry.spool.accepted_critical, telemetry.spool.critical_alloc,
        telemetry.spool.fallback_critical);
    for (size_t i = 0; i < SPOOL_LOSS_COUNT; i++) {
        evbuffer_add_printf(out, "mcpguard_telemetry_spool_critical_loss_spans_total{reason=\"%s\"} %" PRIu64 "\n",
                            trace_spool_loss_names[i], telemetry.spool.critical_losses[i]);
        evbuffer_add_printf(out, "mcpguard_telemetry_spool_loss_spans_total{reason=\"%s\"} %" PRIu64 "\n",
                            trace_spool_loss_names[i], telemetry.spool.loss_spans[i]);
    }
    for (size_t i = 0; i < SPOOL_STAGE_COUNT; i++) {
        evbuffer_add_printf(out, "mcpguard_telemetry_spool_%s_total %" PRIu64 "\n",
                            trace_spool_stage_names[i], telemetry.spool.stages[i]);
    }
    for (unsigned i = 1; i < NET_REASON_COUNT; i++) {
        evbuffer_add_printf(out, "mcpguard_response_reason_total{reason=\"%s\"} %" PRIu64 "\n",
                            names[i], s->reasons[i]);
    }
    evbuffer_add_printf(out, "mcpguard_proxy_queue_bypassed_total %" PRIu64 "\n", s->queue_bypassed);
    for (unsigned i = 0; i < NET_BUFFER_COUNT; i++) {
        evbuffer_add_printf(out, "mcpguard_buffer_bytes{kind=\"%s\"} %zu\n"
                                "mcpguard_buffer_peak_bytes{kind=\"%s\"} %zu\n",
                            buffers[i], s->bytes[i], buffers[i], s->peaks[i]);
    }
    for (unsigned i = 0; i < MCP_UPSTREAMS_MAX; i++) {
        if (routing->ports[i]) {
            const char *server = routing->bindings[i].server;
            evbuffer_add_printf(out,
                "mcpguard_upstream_slots{server=\"%s\"} %u\n"
                "mcpguard_upstream_slots_peak{server=\"%s\"} %u\n"
                "mcpguard_upstream_slot_acquisitions_total{server=\"%s\"} %" PRIu64 "\n"
                "mcpguard_upstream_slot_occupied_ns_total{server=\"%s\"} %" PRIu64 "\n",
                server, proxy->reserved[i], server, s->slot_peak[i], server, s->slot_acquisitions[i],
                server, s->slot_occupied_ns[i]);
            evbuffer_add_printf(out, "mcpguard_upstream_last_status{server=\"%s\"} %d\n",
                                routing->bindings[i].server, s->upstream_last_status[i]);
            evbuffer_add_printf(out, "mcpguard_circuit_breaker_state{server=\"%s\"} %d\n",
                                routing->bindings[i].server, (int)proxy->circuits[i].state);
        }
    }
    evhttp_add_header(evhttp_request_get_output_headers(request), "Content-Type", "text/plain; version=0.0.4");
    evhttp_send_reply(request, 200, NULL, out);
    evbuffer_free(out);
}
