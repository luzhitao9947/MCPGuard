#include "request_lifecycle.h"

#include <stdio.h>

int main(void)
{
    unsigned tested = 0;
    for (enum request_state state = NEW; state <= CANCELLED; state++) {
        for (unsigned connected = 0; connected <= 1; connected++) {
            for (unsigned streaming = 0; streaming <= 1; streaming++) {
                for (uint64_t deadline = 0; deadline <= 3; deadline++) {
                    for (uint64_t now = 0; now <= 4; now++) {
                        enum request_callback_action expected = REQUEST_CALLBACK_IGNORE;
                        if (connected && (state == FORWARDING || (state == STREAMING && streaming))) {
                            expected = !deadline || now < deadline ? REQUEST_CALLBACK_RUN : REQUEST_CALLBACK_EXPIRE;
                        }
                        if (request_callback_check(state, connected != 0, now, deadline, streaming != 0) != expected) {
                            fprintf(stderr, "callback state mismatch at state %d\n", state);
                            return 1;
                        }
                        tested++;
                    }
                }
            }
        }
    }
    printf("%u request callback decisions, including exact deadline ties\n", tested);
    return 0;
}
