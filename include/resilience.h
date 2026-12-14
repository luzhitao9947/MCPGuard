#ifndef MCPGUARD_RESILIENCE_H
#define MCPGUARD_RESILIENCE_H

#include <stdbool.h>
#include <stdint.h>

struct circuit_limits {
    unsigned failures;
    unsigned open_ms;
};

enum circuit_state { CIRCUIT_CLOSED, CIRCUIT_OPEN, CIRCUIT_HALF_OPEN };

struct circuit {
    enum circuit_state state;
    unsigned failures;
    uint64_t reopen_ns;
    uint64_t generation;
};

struct circuit_lease {
    uint64_t generation;
    bool probe;
};

bool circuit_try(struct circuit *circuit, uint64_t now, struct circuit_lease *lease);
void circuit_finish(struct circuit *circuit, const struct circuit_limits *limits,
                    struct circuit_lease lease, uint64_t now, bool failed);
void circuit_cancel(struct circuit *circuit, const struct circuit_limits *limits,
                    struct circuit_lease lease, uint64_t now);

#endif
