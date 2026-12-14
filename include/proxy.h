#ifndef MCPGUARD_PROXY_H
#define MCPGUARD_PROXY_H

#include "net_stats.h"
#include "mrtr.h"
#include "protocol.h"
#include "route_config.h"
#include "resilience.h"
#include "revocation.h"
#include "trace.h"
#include <event2/event.h>
#include <event2/http.h>

struct upstream_pool;
struct proxy_request;
struct security;
struct security_policy;
struct principal_store;
struct approval_worker;
struct faults;
struct legacy;
struct mrtr_store;
struct subscriptions;
struct catalog_cursors;

struct catalog_cache {
    json_object *result;
    uint64_t expires_ns;
};

struct route_snapshot {
    struct route_config config;
    char document_sha256[65];
    struct security_policy *policy;
    struct principal_store *principals;
    struct faults *faults;
    unsigned references;
};

struct proxy {
    struct event_base *base;
    const char *instance_id;
    const char *write_owner;
    uint64_t write_lease_until;
    struct upstream_pool *pool;
    struct security *security;
    struct approval_worker *approvals;
    struct faults *faults;
    struct legacy *legacy;
    struct mrtr_store *mrtr;
    struct subscriptions *subscriptions;
    struct catalog_cursors *catalog_cursors;
    struct mrtr_config mrtr_config;
    bool mrtr_can_input;
    const char *param_header_tool;
    struct telemetry *telemetry;
    struct live_calls *live;
    struct net_stats stats;
    struct catalog_cache catalog[MCP_UPSTREAMS_MAX];
    struct revocations revoked;
    bool expose_metrics;
    bool faults_stopped;
    bool queue_disjoint;
    bool catalog_branches;
    bool adaptive_branches;
    bool single_refresh;
    unsigned refreshing_routes;
    uint64_t last_catalog_ns[MCP_UPSTREAMS_MAX];
    uint64_t last_call_ns[MCP_UPSTREAMS_MAX];
    struct proxy_request *active;
    struct proxy_request *queued_head;
    struct proxy_request *queued_tail;
    struct event *dispatch_queue;
    struct event *lag_tick;
    uint64_t lag_due_ns;
    unsigned count;
    unsigned max_active;
    unsigned max_queued;
    unsigned queue_ms;
    unsigned deadline_ms;
    unsigned catalog_retries;
    unsigned catalog_pages;
    unsigned upstream_limit[MCP_UPSTREAMS_MAX];
    unsigned reserved[MCP_UPSTREAMS_MAX];
    struct circuit_limits circuit_limits;
    struct circuit circuits[MCP_UPSTREAMS_MAX];
    const struct route_config *routing;
    struct route_snapshot *snapshot;
};

void send_json(struct evhttp_request *request, int status, json_object *message);
bool proxy_registered(const struct proxy *proxy, const char *name);
const char *proxy_tool_name(const struct proxy *proxy, const char *name);
bool proxy_forward(struct proxy *proxy, struct evhttp_request *http, json_object *root,
                   const struct mcp_request *rpc, bool list, struct trace *trace,
                   const char *session);
bool proxy_legacy_active(const struct proxy *proxy, const char *session, json_object *id);
void proxy_cancel_legacy(struct proxy *proxy, const char *session, json_object *id);
void route_snapshot_release(struct route_snapshot *snapshot);
void proxy_publish(struct proxy *proxy, struct route_snapshot *snapshot);
void proxy_stop_faults(struct proxy *proxy);
void proxy_revoke(struct proxy *proxy, const struct revocations *revoked);
bool proxy_init(struct proxy *proxy);
void proxy_shutdown(struct proxy *proxy);

#endif
