#define _POSIX_C_SOURCE 200809L
#include <dlfcn.h>
#include <event2/event.h>
#include <stdatomic.h>
#include <stdlib.h>
#include <string.h>

/* One request, no subscriptions or queued waiters. Its first deferred event
 * is the connection-close cleanup. Keep the loop free to run the late page. */
void event_active(struct event *event, int events, short calls)
{
    static atomic_bool delayed;
    if (events == EV_TIMEOUT && calls == 0 && event_get_fd(event) == -1 &&
        !atomic_exchange(&delayed, 1)) {
        struct timeval delay = {.tv_usec = 750000};
        if (event_add(event, &delay) == 0) {
            return;
        }
    }
    void (*next)(struct event *, int, short);
    void *symbol = dlsym(RTLD_NEXT, "event_active");
    _Static_assert(sizeof(next) == sizeof(symbol), "POSIX function pointer size");
    if (!symbol) {
        abort();
    }
    memcpy(&next, &symbol, sizeof(next));
    next(event, events, calls);
}
