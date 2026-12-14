#ifndef MCPGUARD_FAULT_H
#define MCPGUARD_FAULT_H

#include "protocol.h"
#include <stdint.h>

enum fault_direction { FAULT_REQUEST, FAULT_RESPONSE, FAULT_EVENT };
enum fault_point { FAULT_POST_RESPONSE, FAULT_PRE_REQUEST, FAULT_RESPONSE_EVENT, FAULT_WIRE_OUTPUT,
                   FAULT_UPSTREAM_CONNECT, FAULT_RESPONSE_HEADERS };
enum fault_action {
    FAULT_DELAY, FAULT_TIMEOUT, FAULT_HTTP, FAULT_RPC, FAULT_CUT,
    FAULT_BAD_JSON, FAULT_MUTATE, FAULT_TOOL_ERROR, FAULT_DROP, FAULT_DUPLICATE, FAULT_REORDER
};

#define FAULT_WORKFLOW_FIELDS 5
struct fault_workflow {
    bool valid;
    char values[FAULT_WORKFLOW_FIELDS][65];
};

struct faults;
struct fault_effect {
    enum fault_action action;
    enum fault_point point;
    enum fault_direction direction;
    uint64_t seed;
    bool workflow_key;
    unsigned value;
    const char *rule_id;
};

struct route_config;
struct route_document;
struct faults *fault_load(const struct route_config *routing, const struct route_document *document);
struct faults *fault_load_snapshot(const struct route_config *routing, const struct route_document *document);
struct faults *fault_retain(struct faults *faults);
void fault_activate(struct faults *faults);
void fault_free(struct faults *faults);
uint64_t fault_sequence(struct faults *faults);
void fault_workflow_read(struct fault_workflow *workflow, json_object *params);
bool fault_pick(struct faults *faults, enum fault_direction direction, const char *tool,
                json_object *id, uint64_t sequence, json_object *message,
                const struct fault_workflow *workflow, struct fault_effect *effect);

#endif
