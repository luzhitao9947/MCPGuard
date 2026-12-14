#ifndef MCPGUARD_UPSTREAM_H
#define MCPGUARD_UPSTREAM_H

#include "net_stats.h"
#include "trace.h"
#include <stdbool.h>
#include <event2/event.h>
#include <json-c/json.h>

struct upstream_pool;
struct upstream_task;
struct mcp_param_headers;

enum transport_fault_point { TRANSPORT_FAULT_NONE, TRANSPORT_FAULT_CONNECT, TRANSPORT_FAULT_HEADERS };

struct transport_fault {
    enum transport_fault_point point;
    int status;
    bool *applied;
    const bool *stopped;
};

struct upstream_handlers {
    bool (*ready)(void *context);
    bool (*stream)(void *context, json_object *message);
    void (*done)(void *context, int status, json_object *message, bool sse);
    bool allow_state_continuation;
    bool isolate_business_connection;
    bool allow_form_continuation;
    const char *approved_continuation_url;
    const struct mcp_param_headers *parameters;
};

struct upstream_pool *upstream_pool_new(struct event_base *base, struct net_stats *stats, const char *ca_file);
bool upstream_pool_configure_dns(struct upstream_pool *pool, const struct route_config *routing, const char *server);
void upstream_pool_free(struct upstream_pool *pool);
struct upstream_task *upstream_submit(struct upstream_pool *pool, unsigned port,
                                     const char *method, const char *name, json_object *root,
                                     json_object *id, struct upstream_handlers handlers, void *context,
                                     const struct trace *parent, const struct route_binding *binding, bool legacy, bool https,
                                     uint64_t deadline_ns, struct transport_fault fault);
void upstream_cancel(struct upstream_task *task);
void upstream_resume(struct upstream_task *task);

#endif
