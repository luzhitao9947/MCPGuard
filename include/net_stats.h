#ifndef MCPGUARD_NET_STATS_H
#define MCPGUARD_NET_STATS_H

#include "route_config.h"
#include <event2/buffer.h>
#include <event2/http.h>
#include <stdint.h>

enum net_reason {
    NET_OK, NET_GLOBAL_LIMIT, NET_UPSTREAM_LIMIT, NET_QUEUE_FULL, NET_QUEUE_TIMEOUT,
    NET_DEADLINE, NET_UPSTREAM_503, NET_FAULT_503, NET_UPSTREAM_TIMEOUT,
    NET_UPSTREAM_FAILURE, NET_CIRCUIT_OPEN, NET_INTERNAL, NET_PRINCIPAL_LIMIT, NET_TENANT_LIMIT, NET_REASON_COUNT
};

enum net_buffer_kind { NET_INPUT, NET_UPSTREAM_BODY, NET_SSE, NET_OUTPUT, NET_BUFFER_COUNT };

struct proxy;

struct net_stats {
    uint64_t reasons[NET_REASON_COUNT];
    uint64_t offered;
    uint64_t queue_bypassed;
    uint64_t catalog_cache_hits;
    uint64_t snapshot_published, snapshot_rejected, snapshot_skipped;
    uint64_t revocation_published, revocation_rejected;
    uint64_t admitted;
    uint64_t finished, request_us, upstream_completed, queue_completed;
    uint64_t slot_acquisitions[MCP_UPSTREAMS_MAX], slot_occupied_ns[MCP_UPSTREAMS_MAX];
    unsigned slot_peak[MCP_UPSTREAMS_MAX];
    uint64_t security_allowed, security_denied, fault_applied, retries;
    uint64_t queued_total;
    uint64_t cancelled;
    uint64_t queued_cancelled;
    uint64_t queue_wait_us;
    uint64_t upstream_handle_us;
    uint64_t backpressure_total;
    uint64_t backpressure_us;
    uint64_t reactor_lag_us;
    uint64_t approval_completed, approval_queue_us, approval_work_us, approval_unavailable;
    size_t approval_pending;
    unsigned active;
    unsigned peak_active;
    unsigned queued;
    unsigned peak_queued;
    unsigned upstream;
    unsigned peak_upstream;
    int upstream_last_status[MCP_UPSTREAMS_MAX];
    size_t bytes[NET_BUFFER_COUNT];
    size_t peaks[NET_BUFFER_COUNT];
    size_t peak_total;
};

struct net_buffer {
    struct net_stats *stats;
    struct evbuffer *buffer;
    struct evbuffer_cb_entry *callback;
    size_t bytes;
    enum net_buffer_kind kind;
};

void net_response_reason(struct net_stats *stats, struct evhttp_request *request,
                         enum net_reason reason);
void net_metrics_reply(struct evhttp_request *request, const struct proxy *proxy);
void net_buffer_attach(struct net_buffer *watch, struct net_stats *stats,
                       struct evbuffer *buffer, enum net_buffer_kind kind);
void net_buffer_detach(struct net_buffer *watch);

#endif
