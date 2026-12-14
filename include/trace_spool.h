#ifndef MCPGUARD_TRACE_SPOOL_H
#define MCPGUARD_TRACE_SPOOL_H

#include <json-c/json.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#define TRACE_SPOOL_BATCH 48U
#define TRACE_SPOOL_PAYLOAD_BYTES (48U * 1024U)
#define TRACE_SPOOL_SPAN_BYTES 1024U
#define TRACE_SPOOL_INGEST_MAX 16U
#define TRACE_SPOOL_WIRE_GROUPS_MAX 8U

struct trace_spool;

enum spool_result { SPOOL_CONFIRMED = 2, SPOOL_PARTIAL, SPOOL_UNKNOWN, SPOOL_DROPPED, SPOOL_EXPIRED };
enum spool_loss_reason {
    SPOOL_LOSS_PRODUCER_QUEUE, SPOOL_LOSS_STAGING, SPOOL_LOSS_GROUP_SPANS, SPOOL_LOSS_GROUP_BYTES,
    SPOOL_LOSS_SPAN_FORMAT, SPOOL_LOSS_INCOMPLETE, SPOOL_LOSS_ALLOC, SPOOL_LOSS_ROWS,
    SPOOL_LOSS_BYTES, SPOOL_LOSS_EVICTION, SPOOL_LOSS_TRANSACTION, SPOOL_LOSS_STAGING_TTL,
    SPOOL_LOSS_SHUTDOWN, SPOOL_LOSS_COUNT
};
extern const char *const trace_spool_loss_names[SPOOL_LOSS_COUNT];
enum spool_stage {
    SPOOL_SERIALIZED_SPANS, SPOOL_SERIALIZED_BYTES, SPOOL_ASSEMBLED_GROUPS, SPOOL_ASSEMBLED_BYTES,
    SPOOL_BUFFERED_BYTES, SPOOL_CLAIMED_GROUPS, SPOOL_CLAIMED_SPANS, SPOOL_CLAIMED_BYTES,
    SPOOL_REPLAYED_GROUPS, SPOOL_REPLAYED_SPANS, SPOOL_PRODUCER_WAIT_NS, SPOOL_ASSEMBLY_NS,
    SPOOL_EXPORT_NS, SPOOL_EXPORT_BODY_BYTES, SPOOL_STAGE_RESIDENCE_NS, SPOOL_CLAIM_NS, SPOOL_FINISH_NS,
    SPOOL_REPLAYED_BYTES, SPOOL_ASSEMBLED_SPANS, SPOOL_ASSEMBLED_CRITICAL, SPOOL_BUFFERED_CRITICAL,
    SPOOL_OPENING_SPANS, SPOOL_OPENING_CRITICAL, SPOOL_OPENING_UNCLASSIFIED, SPOOL_RECOVERED_UNKNOWN,
    SPOOL_CLAIMED_CRITICAL, SPOOL_CLAIMED_UNCLASSIFIED, SPOOL_REPLAYED_CRITICAL,
    SPOOL_EXPIRED_SPANS, SPOOL_EXPIRED_CRITICAL, SPOOL_CORRUPT_SPANS, SPOOL_CORRUPT_CRITICAL,
    SPOOL_FULL_SPANS, SPOOL_FULL_CRITICAL, SPOOL_PARTIAL_SPANS, SPOOL_PARTIAL_CRITICAL,
    SPOOL_PARTIAL_CONFIRMED, SPOOL_UNKNOWN_SPANS, SPOOL_UNKNOWN_CRITICAL,
    SPOOL_CONFIRMED_CRITICAL_MIN, SPOOL_CONFIRMED_CRITICAL_MAX, SPOOL_ATTEMPT_SPANS, SPOOL_ATTEMPT_CRITICAL,
    SPOOL_BUDGET_SPANS, SPOOL_BUDGET_CRITICAL, SPOOL_STAGE_COUNT
};
extern const char *const trace_spool_stage_names[SPOOL_STAGE_COUNT];
struct spool_batch {
    int64_t id;
    json_object *spans;
    size_t groups;
    size_t critical, unclassified;
};
struct spool_ingest {
    json_object *spans;
    bool important;
    size_t bytes;
    size_t critical;
};
struct spool_health {
    uint64_t pending, bytes, dropped, expired, corrupt, unknown, partial, errors;
    uint64_t inflight_groups;
    uint64_t loss_spans[SPOOL_LOSS_COUNT];
    uint64_t stages[SPOOL_STAGE_COUNT];
    uint64_t generated, producer_accepted, group_buffered, group_rejected, staging_spans, staging_bytes;
    uint64_t generated_critical, accepted_critical, fallback_critical, critical_alloc;
    uint64_t critical_losses[SPOOL_LOSS_COUNT];
    uint64_t buffered_spans, producer_alloc_failed, fallback_spans;
    uint64_t store_transactions, store_us;
    uint64_t disk_peak, database_peak, journal_peak, disk_full;
};

struct trace_spool *trace_spool_open(const char *path, unsigned rows, unsigned lifetime,
                                   unsigned database_kib, unsigned payload_kib);
void trace_spool_close(struct trace_spool *spool);
size_t trace_spool_store_batch(struct trace_spool *spool, const struct spool_ingest *items, size_t count);
void trace_spool_drop(struct trace_spool *spool, enum spool_loss_reason reason, size_t spans);
void trace_spool_critical_loss(struct trace_spool *spool, enum spool_loss_reason reason, size_t count);
void trace_spool_measure(struct trace_spool *spool, enum spool_stage stage, uint64_t amount);
void trace_spool_prune(struct trace_spool *spool);
struct spool_batch trace_spool_claim(struct trace_spool *spool, unsigned max_groups);
struct spool_batch trace_spool_claim_policy(struct trace_spool *spool, unsigned max_groups, bool critical_single);
void trace_spool_finish(struct trace_spool *spool, int64_t id, enum spool_result result, size_t confirmed);
struct spool_health trace_spool_health(const struct trace_spool *spool);

#endif
