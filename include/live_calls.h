#ifndef MCPGUARD_LIVE_CALLS_H
#define MCPGUARD_LIVE_CALLS_H

#include "trace.h"
#include <event2/http.h>

struct live_calls;

/* Owned by the data-plane reactor. The root starts on the synchronous stack.
 * On admission proxy_request assumes sole ownership until its terminal callback.
 * Child spans borrow the observation only during their parent request. */
struct live_calls *live_calls_open(void);
void live_calls_close(struct live_calls *calls);
void live_begin(struct live_calls *calls, struct trace *trace, bool legacy);
void live_identify(const struct trace *trace, json_object *root, const char *authorization);
void live_invalid_token(const struct trace *trace);
void live_policy(const struct trace *trace, const char *reason);
void live_response(const struct trace *trace, json_object *message);
void live_upstream(const struct trace *trace, const char *server, int status, const char *result, bool submitted);
void live_finish(struct trace *trace, const struct trace_details *details);
void live_reply(struct evhttp_request *request, const struct live_calls *calls, const char *epoch);

#endif
