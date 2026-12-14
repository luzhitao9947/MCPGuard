#ifndef MCPGUARD_ROUTE_RELOAD_H
#define MCPGUARD_ROUTE_RELOAD_H

#include "proxy.h"

struct route_reload;
struct route_reload *route_reload_open(struct proxy *proxy, const struct route_document *initial,
                                       const char *candidate, const char *database, const char *revoke_file);
bool route_admin_listen(struct route_reload *reload, unsigned port, const char *token,
                        const char *read_token, const char *web_root, const char *evidence_root);
void route_reload_close(struct route_reload *reload);

#endif
