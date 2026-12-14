#ifndef MCPGUARD_UPSTREAM_DNS_H
#define MCPGUARD_UPSTREAM_DNS_H

#include "route_config.h"
#include <event2/event.h>

struct upstream_dns;
struct upstream_dns *upstream_dns_open(struct event_base *base, const struct route_config *routing, const char *server);
void upstream_dns_close(struct upstream_dns *resolver);
const char *upstream_dns_address(const struct upstream_dns *resolver, unsigned port);

#endif
