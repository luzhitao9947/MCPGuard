#ifndef MCPGUARD_APPROVAL_WORKER_H
#define MCPGUARD_APPROVAL_WORKER_H

#include "route_config.h"
#include "security.h"
#include <event2/event.h>

struct approval_worker;
struct approval_waiter;
struct net_stats;

struct approval_worker *approval_worker_open(struct event_base *base, struct security *security, struct net_stats *stats);
void approval_worker_close(struct approval_worker *worker);

typedef void (*approval_done)(void *context, const char *const *reasons);
struct approval_waiter *approval_submit(struct approval_worker *worker,
                                        const struct security_pin *pins, size_t count,
                                        approval_done done, void *context);
struct approval_waiter *approval_submit_operation(struct approval_worker *worker, const struct operation_entry *entry,
                                                  approval_done done, void *context);
void approval_cancel(struct approval_waiter *waiter);

#endif
