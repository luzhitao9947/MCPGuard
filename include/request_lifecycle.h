#ifndef MCPGUARD_REQUEST_LIFECYCLE_H
#define MCPGUARD_REQUEST_LIFECYCLE_H

#include <stdbool.h>
#include <stdint.h>

enum request_state {
    NEW, RECEIVING, VALIDATING, QUEUED, FORWARDING, STREAMING, DRAINING, COMPLETED, FAILED, CANCELLED
};

enum request_callback_action { REQUEST_CALLBACK_IGNORE, REQUEST_CALLBACK_RUN, REQUEST_CALLBACK_EXPIRE };

static inline enum request_callback_action request_callback_check(enum request_state state, bool connected,
                                                                  uint64_t now, uint64_t deadline,
                                                                  bool streaming_allowed)
{
    if (!connected || (state != FORWARDING && (state != STREAMING || !streaming_allowed))) {
        return REQUEST_CALLBACK_IGNORE;
    }
    return deadline && now >= deadline ? REQUEST_CALLBACK_EXPIRE : REQUEST_CALLBACK_RUN;
}

#endif
