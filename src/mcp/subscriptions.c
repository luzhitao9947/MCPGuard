#include "subscriptions.h"
#include "mrtr.h"
#include "security.h"
#include "proxy.h"

#include <event2/buffer.h>
#include <event2/bufferevent.h>
#include <openssl/crypto.h>
#include <stdlib.h>
#include <string.h>

#define SUBSCRIPTIONS_MAX 8
#define SUBSCRIPTIONS_PER_CLIENT 2
#define SUBSCRIPTIONS_OUTPUT_MAX 16384U
#define SUBSCRIPTION_ID "io.modelcontextprotocol/subscriptionId"

struct listener {
    struct evhttp_connection *connection;
    struct evhttp_request *request;
    struct event *timer, *peer, *reap;
    json_object *id;
    unsigned char principal[MCP_MRTR_PRINCIPAL_BYTES];
    bool closing, changed;
};

struct subscriptions {
    struct event_base *base;
    struct event *changes;
    unsigned max_seconds;
    struct timeval coalesce;
    struct listener listeners[SUBSCRIPTIONS_MAX];
};

static void release(struct listener *listener)
{
    if (listener->timer) {
        event_free(listener->timer);
    }
    if (listener->peer) {
        event_free(listener->peer);
    }
    if (listener->reap) {
        event_free(listener->reap);
    }
    json_object_put(listener->id);
    *listener = (struct listener){0};
}

static void reap_request(evutil_socket_t fd, short events, void *context)
{
    (void)fd;
    (void)events;
    struct listener *listener = context;
    evhttp_request_free(listener->request);
    release(listener);
}

static void closed(struct evhttp_connection *connection, void *context)
{
    (void)connection;
    struct listener *listener = context;
    evhttp_request_set_on_complete_cb(listener->request, NULL, NULL);
    listener->connection = NULL;
    event_del(listener->peer);
    event_del(listener->timer);
    /* The connection still has access to the owned request until it unwinds. */
    event_active(listener->reap, EV_TIMEOUT, 0);
}

static void completed(struct evhttp_request *request, void *context)
{
    (void)request;
    struct listener *listener = context;
    evhttp_connection_set_closecb(listener->connection, NULL, NULL);
    release(listener);
}

static bool emit(struct listener *listener, json_object *message)
{
    struct evbuffer *output = bufferevent_get_output(evhttp_connection_get_bufferevent(listener->connection));
    size_t length = 0;
    const char *data = message ? json_object_to_json_string_length(message, JSON_C_TO_STRING_PLAIN, &length) : NULL;
    bool ok = data && length + 16 <= SUBSCRIPTIONS_OUTPUT_MAX &&
        evbuffer_get_length(output) <= SUBSCRIPTIONS_OUTPUT_MAX - length - 16;
    struct evbuffer *chunk = ok ? evbuffer_new() : NULL;
    if (chunk) {
        ok = evbuffer_add_printf(chunk, "data: %s\n\n", data) >= 0;
        if (ok) {
            evhttp_send_reply_chunk(listener->request, chunk);
        }
        evbuffer_free(chunk);
    } else {
        ok = false;
    }
    json_object_put(message);
    return ok;
}

static json_object *notification(const struct listener *listener, bool acknowledge)
{
    json_object *wire = json_object_new_object();
    json_object *params = json_object_new_object();
    json_object *meta = json_object_new_object();
    json_object_object_add(wire, "jsonrpc", json_object_new_string("2.0"));
    json_object_object_add(wire, "method", json_object_new_string(acknowledge ?
        "notifications/subscriptions/acknowledged" : "notifications/tools/list_changed"));
    json_object_object_add(wire, "params", params);
    json_object_object_add(params, "_meta", meta);
    json_object_object_add(meta, SUBSCRIPTION_ID, json_object_get(listener->id));
    if (acknowledge) {
        json_object *filters = json_object_new_object();
        json_object_object_add(filters, "toolsListChanged", json_object_new_boolean(true));
        json_object_object_add(params, "notifications", filters);
    }
    return wire;
}

static void deadline(evutil_socket_t fd, short events, void *context)
{
    (void)fd;
    (void)events;
    struct listener *listener = context;
    if (listener->closing) {
        evhttp_connection_free(listener->connection);
        return;
    }
    listener->closing = true;
    json_object *final = mcp_discover(listener->id);
    json_object *result = mcp_field(final, "result", json_type_object);
    json_object_object_del(result, "capabilities");
    json_object_object_del(result, "supportedVersions");
    if (!emit(listener, final)) {
        evhttp_connection_free(listener->connection);
        return;
    }
    struct timeval drain = {1, 0};
    evtimer_add(listener->timer, &drain);
    evhttp_send_reply_end(listener->request);
}

static void peer_closed(evutil_socket_t fd, short events, void *context)
{
    (void)fd;
    (void)events;
    struct listener *listener = context;
    evhttp_connection_free(listener->connection);
}

static void flush_changes(evutil_socket_t fd, short events, void *context)
{
    (void)fd;
    (void)events;
    struct subscriptions *subscriptions = context;
    for (size_t i = 0; i < SUBSCRIPTIONS_MAX; i++) {
        struct listener *slot = &subscriptions->listeners[i];
        if (slot->connection && !slot->closing && slot->changed) {
            slot->changed = false;
            if (!emit(slot, notification(slot, false))) {
                evhttp_connection_free(slot->connection);
            }
        }
    }
}

struct subscriptions *subscriptions_open(struct event_base *base, unsigned max_seconds, unsigned coalesce_ms)
{
    if (!(event_base_get_features(base) & EV_FEATURE_EARLY_CLOSE)) {
        return NULL;
    }
    struct subscriptions *subscriptions = calloc(1, sizeof(*subscriptions));
    if (subscriptions) {
        subscriptions->base = base;
        subscriptions->max_seconds = max_seconds;
        subscriptions->coalesce = (struct timeval){(time_t)(coalesce_ms / 1000), (long)(coalesce_ms % 1000) * 1000};
        subscriptions->changes = evtimer_new(base, flush_changes, subscriptions);
        if (!subscriptions->changes) {
            free(subscriptions);
            return NULL;
        }
    }
    return subscriptions;
}

void subscriptions_close(struct subscriptions *subscriptions)
{
    if (subscriptions) {
        event_free(subscriptions->changes);
    }
    for (size_t i = 0; subscriptions && i < SUBSCRIPTIONS_MAX; i++) {
        struct listener *listener = &subscriptions->listeners[i];
        if (listener->connection) {
            evhttp_connection_free(listener->connection);
        }
        if (listener->request) {
            reap_request(-1, 0, listener);
        }
    }
    free(subscriptions);
}

void subscriptions_start(struct subscriptions *subscriptions, struct evhttp_request *request,
                         const struct mcp_request *rpc, const char *authorization, const unsigned char *actor)
{
    json_object *filters = mcp_field(rpc->params, "notifications", json_type_object);
    unsigned char principal[MCP_MRTR_PRINCIPAL_BYTES];
    if (!filters || json_object_object_length(filters) != 1 ||
        !json_object_get_boolean(mcp_field(filters, "toolsListChanged", json_type_boolean)) ||
        (!actor && !mrtr_principal(authorization, principal))) {
        send_json(request, 400, mcp_error(rpc->id, -32602, "Expected toolsListChanged subscription", NULL));
        return;
    }
    if (actor) {
        memcpy(principal, actor, sizeof(principal));
    }
    unsigned client = 0;
    struct listener *slot = NULL;
    for (size_t i = 0; i < SUBSCRIPTIONS_MAX; i++) {
        struct listener *item = &subscriptions->listeners[i];
        if (!item->request && !slot) {
            slot = item;
        } else if (item->request && !CRYPTO_memcmp(principal, item->principal, sizeof(principal))) {
            client++;
        }
    }
    if (!slot || client >= SUBSCRIPTIONS_PER_CLIENT) {
        send_json(request, 503, mcp_error(rpc->id, -32603, "Subscription capacity exhausted", NULL));
        return;
    }
    struct evhttp_connection *connection = evhttp_request_get_connection(request);
    struct bufferevent *buffer = evhttp_connection_get_bufferevent(connection);
    slot->timer = evtimer_new(subscriptions->base, deadline, slot);
    slot->peer = event_new(subscriptions->base, bufferevent_getfd(buffer), EV_CLOSED | EV_PERSIST, peer_closed, slot);
    slot->reap = evtimer_new(subscriptions->base, reap_request, slot);
    struct timeval lifetime = {(time_t)subscriptions->max_seconds, 0};
    if (!slot->timer || !slot->peer || !slot->reap || evtimer_add(slot->timer, &lifetime) || event_add(slot->peer, NULL)) {
        release(slot);
        send_json(request, 503, mcp_error(rpc->id, -32603, "Subscription unavailable", NULL));
        return;
    }
    slot->id = json_object_get(rpc->id);
    slot->connection = connection;
    slot->request = request;
    memcpy(slot->principal, principal, sizeof(principal));
    evhttp_add_header(evhttp_request_get_output_headers(request), "Content-Type", "text/event-stream");
    evhttp_add_header(evhttp_request_get_output_headers(request), "Connection", "close");
    evhttp_connection_set_timeout(connection, 0);
    evhttp_request_own(request);
    evhttp_connection_set_closecb(connection, closed, slot);
    evhttp_request_set_on_complete_cb(request, completed, slot);
    evhttp_send_reply_start(request, 200, NULL);
    if (!emit(slot, notification(slot, true))) {
        event_active(slot->peer, EV_CLOSED, 0);
    }
}

void subscriptions_changed(struct subscriptions *subscriptions, bool finish)
{
    if (!subscriptions) {
        return;
    }
    bool pending = false;
    if (finish) {
        event_del(subscriptions->changes);
    }
    for (size_t i = 0; i < SUBSCRIPTIONS_MAX; i++) {
        struct listener *slot = &subscriptions->listeners[i];
        if (!slot->connection || slot->closing) {
            continue;
        }
        if (!finish) {
            slot->changed = true;
            pending = true;
        } else if (!emit(slot, notification(slot, false))) {
            evhttp_connection_free(slot->connection);
        } else {
            slot->changed = false;
            deadline(-1, 0, slot);
        }
    }
    if (pending && !evtimer_pending(subscriptions->changes, NULL)) {
        if (evtimer_add(subscriptions->changes, &subscriptions->coalesce)) {
            flush_changes(-1, 0, subscriptions);
        }
    }
}

void subscriptions_revalidate(struct subscriptions *subscriptions, const struct principal_store *principals)
{
    for (size_t i = 0; subscriptions && i < SUBSCRIPTIONS_MAX; i++) {
        struct listener *slot = &subscriptions->listeners[i];
        if (slot->connection && !security_subscription_preserved(principals, slot->principal)) {
            evhttp_connection_free(slot->connection);
        }
    }
}
