#include "resilience.h"

static void open_circuit(struct circuit *circuit, const struct circuit_limits *limits, uint64_t now)
{
    circuit->state = CIRCUIT_OPEN;
    circuit->reopen_ns = now + (uint64_t)limits->open_ms * 1000000;
    circuit->generation++;
}

bool circuit_try(struct circuit *circuit, uint64_t now, struct circuit_lease *lease)
{
    if (circuit->state == CIRCUIT_HALF_OPEN || (circuit->state == CIRCUIT_OPEN && now < circuit->reopen_ns)) {
        return false;
    }
    if (circuit->state == CIRCUIT_OPEN) {
        circuit->state = CIRCUIT_HALF_OPEN;
    }
    *lease = (struct circuit_lease){circuit->generation, circuit->state == CIRCUIT_HALF_OPEN};
    return true;
}

void circuit_finish(struct circuit *circuit, const struct circuit_limits *limits,
                    struct circuit_lease lease, uint64_t now, bool failed)
{
    if (!limits->failures || circuit->generation != lease.generation) {
        return;
    }
    if (failed) {
        if (lease.probe || ++circuit->failures >= limits->failures) {
            open_circuit(circuit, limits, now);
        }
        return;
    }
    circuit->failures = 0;
    if (lease.probe) {
        circuit->state = CIRCUIT_CLOSED;
        circuit->generation++;
    }
}

void circuit_cancel(struct circuit *circuit, const struct circuit_limits *limits,
                    struct circuit_lease lease, uint64_t now)
{
    if (lease.probe && circuit->state == CIRCUIT_HALF_OPEN && circuit->generation == lease.generation) {
        open_circuit(circuit, limits, now);
    }
}
