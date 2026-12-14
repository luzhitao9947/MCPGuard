#ifndef MCPGUARD_TRACE_GROUPS_H
#define MCPGUARD_TRACE_GROUPS_H

#include "trace_spool.h"

struct spool_group {
    uint64_t id, updated, started;
    size_t bytes;
    unsigned observed;
    enum spool_loss_reason rejected;
    unsigned critical;
    json_object *spans;
};

struct spool_groups {
    struct spool_group slots[64];
    size_t active, spans, bytes;
    uint64_t buffered, rejected;
};

struct spool_ingest spool_group_record(struct spool_groups *groups, struct trace_spool *spool, uint64_t id, uint64_t now,
                                     unsigned ordinal, bool terminal, bool important, json_object *span);
void spool_groups_prune(struct spool_groups *groups, struct trace_spool *spool, uint64_t now, bool stopping);

#endif
