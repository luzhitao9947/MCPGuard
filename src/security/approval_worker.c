#define _POSIX_C_SOURCE 200809L
#include "approval_worker.h"
#include "net_stats.h"
#include "operation_ledger.h"
#include "trace.h"

#include <errno.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <unistd.h>

#define APPROVAL_JOBS 32

struct approval_request {
    size_t count;
    uint64_t submitted_ns;
    union {
        struct security_pin pins[MCP_UPSTREAM_TOOLS_MAX];
        struct operation_entry operation;
    };
};

static size_t request_length(size_t count)
{
    size_t payload = count ? count * sizeof(struct security_pin) : sizeof(struct operation_entry);
    return offsetof(struct approval_request, pins) + payload;
}

struct approval_reply {
    const char *reasons[MCP_UPSTREAM_TOOLS_MAX];
    uint64_t queued_us, work_us;
    unsigned unavailable;
};

struct approval_waiter {
    approval_done done;
    void *context;
    struct operation_entry cancel_entry;
};

struct approval_worker {
    struct security *security;
    struct net_stats *stats;
    int socket[2];
    struct event *readable;
    pthread_t thread;
    atomic_bool stopping;
    /* Only the Reactor touches waiters. The worker returns packets in dispatch order. */
    struct approval_waiter waiters[APPROVAL_JOBS];
    size_t first, count;
};

static void *observe(void *context)
{
    struct approval_worker *worker = context;
    for (;;) {
        struct approval_request request;
        ssize_t size = recv(worker->socket[1], &request, sizeof(request), 0);
        if (size < 0 && errno == EINTR) {
            continue;
        }
        if (size < (ssize_t)offsetof(struct approval_request, pins) ||
            request.count > MCP_UPSTREAM_TOOLS_MAX ||
            atomic_load(&worker->stopping)) {
            return NULL;
        }
        if (size != (ssize_t)request_length(request.count)) {
            return NULL;
        }
        uint64_t start = trace_now().mono_ns;
        struct approval_reply reply;
        memset(&reply, 0, sizeof(reply));
        reply.queued_us = (start - request.submitted_ns) / 1000;
        if (!request.count) {
            reply.reasons[0] = security_record_operation(worker->security, &request.operation);
            if (reply.reasons[0] && request.operation.state != OPERATION_PERMITTED) {
                fputs("operation_ledger=terminal_persistence_failed\n", stderr);
            }
        }
        for (size_t i = 0; i < request.count; i++) {
            const char *reason = security_pin_check(worker->security, &request.pins[i]);
            reply.reasons[i] = reason;
            reply.unavailable += reason && !strcmp(reason, "baseline_unavailable");
        }
        reply.work_us = (trace_now().mono_ns - start) / 1000;
        do {
            size = send(worker->socket[1], &reply, sizeof(reply), MSG_NOSIGNAL);
        } while (size < 0 && errno == EINTR);
        if (size != sizeof(reply)) {
            return NULL;
        }
    }
}

static void complete(evutil_socket_t fd, short events, void *context)
{
    (void)events;
    struct approval_worker *worker = context;
    struct approval_reply reply;
    if (recv(fd, &reply, sizeof(reply), MSG_DONTWAIT) != sizeof(reply)) {
        return;
    }
    struct approval_waiter waiter = worker->waiters[worker->first];
    worker->first = (worker->first + 1) % APPROVAL_JOBS;
    worker->count--;
    worker->stats->approval_pending = worker->count;
    worker->stats->approval_completed++;
    worker->stats->approval_queue_us += reply.queued_us;
    worker->stats->approval_work_us += reply.work_us;
    worker->stats->approval_unavailable += reply.unavailable;
    if (waiter.done) {
        waiter.done(waiter.context, reply.reasons);
    } else if (waiter.cancel_entry.state == OPERATION_CANCELLED_BEFORE_DISPATCH && !reply.reasons[0] &&
               !approval_submit_operation(worker, &waiter.cancel_entry, NULL, NULL)) {
        fputs("operation_ledger=cancelled_update_unavailable\n", stderr);
    }
}

static struct approval_waiter *submit(struct approval_worker *worker, const struct approval_request *request,
                                      approval_done done, void *context)
{
    if (!worker || worker->count == APPROVAL_JOBS) {
        return NULL;
    }
    size_t length = request_length(request->count);
    if (send(worker->socket[0], request, length, MSG_DONTWAIT | MSG_NOSIGNAL) != (ssize_t)length) {
        return NULL;
    }
    size_t slot = (worker->first + worker->count) % APPROVAL_JOBS;
    worker->waiters[slot] = (struct approval_waiter){.done = done, .context = context};
    worker->count++;
    worker->stats->approval_pending = worker->count;
    return &worker->waiters[slot];
}

struct approval_waiter *approval_submit(struct approval_worker *worker,
                                        const struct security_pin *pins, size_t count,
                                        approval_done done, void *context)
{
    if (!count || count > MCP_UPSTREAM_TOOLS_MAX) {
        return NULL;
    }
    struct approval_request request;
    /* Initialize the entire transmitted prefix and leave caller padding out of the packet. */
    memset(&request, 0, request_length(count));
    request.count = count;
    request.submitted_ns = trace_now().mono_ns;
    for (size_t i = 0; i < count; i++) {
        struct security_pin *pin = &request.pins[i];
        memcpy(pin->key, pins[i].key, sizeof(pin->key));
        memcpy(pin->digest, pins[i].digest, sizeof(pin->digest));
        memcpy(pin->sections.digests, pins[i].sections.digests, sizeof(pin->sections.digests));
        pin->record_sections = pins[i].record_sections;
        pin->port = pins[i].port;
        pin->enroll = pins[i].enroll;
    }
    return submit(worker, &request, done, context);
}

struct approval_waiter *approval_submit_operation(struct approval_worker *worker, const struct operation_entry *entry,
                                                  approval_done done, void *context)
{
    struct approval_request request;
    memset(&request, 0, request_length(0));
    request.submitted_ns = trace_now().mono_ns;
    memcpy(request.operation.key, entry->key, sizeof(request.operation.key));
    memcpy(request.operation.scope, entry->scope, sizeof(request.operation.scope));
    request.operation.state = entry->state;
    struct approval_waiter *waiter = submit(worker, &request, done, context);
    if (waiter && entry->state == OPERATION_PERMITTED) {
        waiter->cancel_entry = *entry;
        waiter->cancel_entry.state = OPERATION_CANCELLED_BEFORE_DISPATCH;
    }
    return waiter;
}

void approval_cancel(struct approval_waiter *waiter)
{
    if (waiter) {
        waiter->done = NULL;
        waiter->context = NULL;
    }
}

struct approval_worker *approval_worker_open(struct event_base *base, struct security *security, struct net_stats *stats)
{
    struct approval_worker *worker = calloc(1, sizeof(*worker));
    if (!worker) {
        return NULL;
    }
    worker->security = security;
    worker->stats = stats;
    atomic_init(&worker->stopping, false);
    if (socketpair(AF_UNIX, SOCK_SEQPACKET | SOCK_CLOEXEC, 0, worker->socket) == 0) {
        worker->readable = event_new(base, worker->socket[0], EV_READ | EV_PERSIST, complete, worker);
        if (worker->readable && event_add(worker->readable, NULL) == 0 &&
            pthread_create(&worker->thread, NULL, observe, worker) == 0) {
            return worker;
        }
        if (worker->readable) {
            event_free(worker->readable);
        }
        close(worker->socket[0]);
        close(worker->socket[1]);
    }
    free(worker);
    return NULL;
}

void approval_worker_close(struct approval_worker *worker)
{
    if (worker) {
        event_free(worker->readable);
        atomic_store(&worker->stopping, true);
        shutdown(worker->socket[0], SHUT_RDWR);
        pthread_join(worker->thread, NULL);
        close(worker->socket[0]);
        close(worker->socket[1]);
        free(worker);
    }
}
