#ifndef MCPGUARD_SUBSCRIPTIONS_H
#define MCPGUARD_SUBSCRIPTIONS_H

#include "protocol.h"
#include <event2/http.h>

struct subscriptions;
struct principal_store;
struct subscriptions *subscriptions_open(struct event_base *base, unsigned max_seconds, unsigned coalesce_ms);
void subscriptions_close(struct subscriptions *subscriptions);
void subscriptions_start(struct subscriptions *subscriptions, struct evhttp_request *request,
                         const struct mcp_request *rpc, const char *authorization, const unsigned char *actor);
void subscriptions_changed(struct subscriptions *subscriptions, bool finish);
void subscriptions_revalidate(struct subscriptions *subscriptions, const struct principal_store *principals);

#endif
