#define _POSIX_C_SOURCE 200809L
#include "upstream_dns.h"
#include "trace.h"

#include <arpa/inet.h>
#include <event2/dns.h>
#include <stdlib.h>
#include <string.h>

#define ANSWERS_MAX 16
#define TTL_MAX 60

struct dns_route {
    struct evdns_base *base;
    struct event *timer;
    char host[MCP_UPSTREAM_TLS_NAME_MAX + 1];
    char address[MCP_UPSTREAM_IP_MAX + 1];
    unsigned char network[16];
    int family;
    unsigned prefix, port;
    uint64_t expires;
};

struct upstream_dns {
    struct evdns_base *base;
    struct dns_route routes[MCP_UPSTREAMS_MAX];
};

static void schedule(struct dns_route *route, unsigned seconds)
{
    struct timeval interval = {(time_t)seconds, 0};
    evtimer_add(route->timer, &interval);
}

static bool in_range(const struct dns_route *route, const unsigned char *answer)
{
    unsigned bytes = route->prefix / 8, rest = route->prefix % 8;
    return !memcmp(route->network, answer, bytes) &&
        (!rest || ((route->network[bytes] ^ answer[bytes]) >> (8 - rest)) == 0);
}

static void resolved(int result, char type, int count, int ttl, void *addresses, void *context)
{
    struct dns_route *route = context;
    route->expires = 0;
    route->address[0] = '\0';
    unsigned size = route->family == AF_INET ? 4U : 16U;
    if (result != DNS_ERR_NONE || !addresses || count <= 0 || count > ANSWERS_MAX || ttl <= 0 ||
        type != (route->family == AF_INET ? DNS_IPv4_A : DNS_IPv6_AAAA)) {
        schedule(route, 1);
        return;
    }
    const unsigned char *answers = addresses;
    for (int i = 0; i < count; i++) {
        const unsigned char *candidate = answers + (size_t)i * size;
        char text[MCP_UPSTREAM_IP_MAX + 1];
        if (!in_range(route, candidate) || !inet_ntop(route->family, candidate, text, sizeof(text)) ||
            !route_pinned_address(text)) {
            schedule(route, 1);
            return;
        }
    }
    if (inet_ntop(route->family, answers, route->address, sizeof(route->address))) {
        unsigned valid = (unsigned)(ttl < TTL_MAX ? ttl : TTL_MAX);
        route->expires = trace_now().mono_ns + (uint64_t)valid * 1000000000;
        schedule(route, valid);
    } else {
        schedule(route, 1);
    }
}

static void refresh(evutil_socket_t fd, short events, void *context)
{
    (void)fd;
    (void)events;
    struct dns_route *route = context;
    struct evdns_request *request = route->family == AF_INET ?
        evdns_base_resolve_ipv4(route->base, route->host, DNS_QUERY_NO_SEARCH, resolved, route) :
        evdns_base_resolve_ipv6(route->base, route->host, DNS_QUERY_NO_SEARCH, resolved, route);
    if (!request) {
        schedule(route, 1);
    }
}

static bool loopback_resolver(const char *server)
{
    const char *port = NULL;
    if (server && !strncmp(server, "127.0.0.1:", 10)) {
        port = server + 10;
    } else if (server && !strncmp(server, "[::1]:", 6)) {
        port = server + 6;
    }
    if (!port || !*port || strlen(port) > 5 || strspn(port, "0123456789") != strlen(port)) {
        return false;
    }
    unsigned long number = strtoul(port, NULL, 10);
    return number && number <= 65535;
}

struct upstream_dns *upstream_dns_open(struct event_base *base, const struct route_config *routing, const char *server)
{
    if (!loopback_resolver(server)) {
        return NULL;
    }
    struct upstream_dns *resolver = calloc(1, sizeof(*resolver));
    if (!resolver) {
        return NULL;
    }
    resolver->base = evdns_base_new(base, 0);
    if (!resolver->base || evdns_base_nameserver_ip_add(resolver->base, server) ||
        evdns_base_set_option(resolver->base, "timeout", "1") ||
        evdns_base_set_option(resolver->base, "attempts", "1")) {
        upstream_dns_close(resolver);
        return NULL;
    }
    for (size_t i = 0; i < MCP_UPSTREAMS_MAX; i++) {
        const struct route_binding *binding = &routing->bindings[i];
        if (!binding->dns_family) {
            continue;
        }
        struct dns_route *route = &resolver->routes[i];
        route->base = resolver->base;
        route->family = binding->dns_family;
        route->prefix = binding->dns_prefix;
        route->port = routing->ports[i];
        memcpy(route->network, binding->dns_network, sizeof(route->network));
        memcpy(route->host, binding->tls_name, sizeof(route->host));
        route->timer = evtimer_new(base, refresh, route);
        if (!route->timer) {
            upstream_dns_close(resolver);
            return NULL;
        }
        event_active(route->timer, EV_TIMEOUT, 0);
    }
    return resolver;
}

void upstream_dns_close(struct upstream_dns *resolver)
{
    if (resolver) {
        if (resolver->base) {
            evdns_base_free(resolver->base, 0);
        }
        for (size_t i = 0; i < MCP_UPSTREAMS_MAX; i++) {
            if (resolver->routes[i].timer) {
                event_free(resolver->routes[i].timer);
            }
        }
        free(resolver);
    }
}

const char *upstream_dns_address(const struct upstream_dns *resolver, unsigned port)
{
    for (size_t i = 0; resolver && i < MCP_UPSTREAMS_MAX; i++) {
        const struct dns_route *route = &resolver->routes[i];
        if (route->port == port && route->expires > trace_now().mono_ns) {
            return route->address;
        }
    }
    return NULL;
}
