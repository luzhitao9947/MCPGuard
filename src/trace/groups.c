#include "groups.h"

#define STAGING_BYTES (128U * 1024U)
#define GROUP_TTL_NS UINT64_C(30000000000)

static void release_payload(struct spool_groups *groups, struct spool_group *group)
{
    if (group->spans) {
        groups->spans -= json_object_array_length(group->spans);
        groups->bytes -= group->bytes;
        json_object_put(group->spans);
        group->spans = NULL;
        group->bytes = 0;
    }
}

static void reject(struct spool_groups *groups, struct trace_spool *spool, struct spool_group *group,
                   enum spool_loss_reason reason)
{
    trace_spool_drop(spool, reason, group->spans ? json_object_array_length(group->spans) + 1 : 1);
    trace_spool_critical_loss(spool, reason, group->critical);
    release_payload(groups, group);
    group->rejected = reason;
}

static struct spool_group *find_group(struct spool_groups *groups, uint64_t id, unsigned ordinal)
{
    struct spool_group *empty = NULL;
    for (size_t i = 0; i < sizeof(groups->slots) / sizeof(groups->slots[0]); i++) {
        struct spool_group *group = &groups->slots[i];
        if (group->id == id) {
            return group;
        }
        if (!group->id && !empty) {
            empty = group;
        }
    }
    if (ordinal == 1 && empty) {
        *empty = (struct spool_group){.id = id, .rejected = SPOOL_LOSS_COUNT};
        groups->active++;
        return empty;
    }
    return NULL;
}

struct spool_ingest spool_group_record(struct spool_groups *groups, struct trace_spool *spool, uint64_t id, uint64_t now,
                                     unsigned ordinal, bool terminal, bool important, json_object *span)
{
    struct spool_ingest ready = {0};
    struct spool_group *group = id && ordinal ? find_group(groups, id, ordinal) : NULL;
    if (!group) {
        trace_spool_drop(spool, !id || ordinal == 1 ? SPOOL_LOSS_STAGING : SPOOL_LOSS_INCOMPLETE, 1);
        trace_spool_critical_loss(spool, !id || ordinal == 1 ? SPOOL_LOSS_STAGING : SPOOL_LOSS_INCOMPLETE, important);
        groups->rejected += terminal;
        json_object_put(span);
        return ready;
    }
    if (!group->started) {
        group->started = now;
    }
    group->updated = now;
    group->critical += important;
    if (group->rejected != SPOOL_LOSS_COUNT) {
        trace_spool_drop(spool, group->rejected, 1);
        trace_spool_critical_loss(spool, group->rejected, important);
    } else if (ordinal != ++group->observed) {
        reject(groups, spool, group, SPOOL_LOSS_INCOMPLETE);
    } else {
        size_t size = 0;
        const char *encoded = span ? json_object_to_json_string_length(span, JSON_C_TO_STRING_PLAIN, &size) : NULL;
        size_t count = group->spans ? json_object_array_length(group->spans) : 0;
        size_t added = size + (count ? 1U : 2U);
        if (encoded) {
            trace_spool_measure(spool, SPOOL_SERIALIZED_SPANS, 1);
            trace_spool_measure(spool, SPOOL_SERIALIZED_BYTES, size);
        }
        if (!encoded) {
            reject(groups, spool, group, SPOOL_LOSS_ALLOC);
        } else if (size > TRACE_SPOOL_SPAN_BYTES) {
            reject(groups, spool, group, SPOOL_LOSS_SPAN_FORMAT);
        } else if (count == TRACE_SPOOL_BATCH) {
            reject(groups, spool, group, SPOOL_LOSS_GROUP_SPANS);
        } else if (added > TRACE_SPOOL_PAYLOAD_BYTES - group->bytes) {
            reject(groups, spool, group, SPOOL_LOSS_GROUP_BYTES);
        } else if (added > STAGING_BYTES - groups->bytes) {
            reject(groups, spool, group, SPOOL_LOSS_STAGING);
        } else {
            if (!group->spans) {
                group->spans = json_object_new_array_ext(4);
            }
            if (!group->spans || json_object_array_add(group->spans, span)) {
                reject(groups, spool, group, SPOOL_LOSS_ALLOC);
            } else {
                span = NULL;
                group->bytes += added;
                groups->bytes += added;
                groups->spans++;
            }
        }
    }
    json_object_put(span);
    if (terminal) {
        ready = (struct spool_ingest){json_object_get(group->spans), group->critical != 0, group->bytes, group->critical};
        if (ready.spans) {
            trace_spool_measure(spool, SPOOL_ASSEMBLED_SPANS, json_object_array_length(ready.spans));
            trace_spool_measure(spool, SPOOL_ASSEMBLED_CRITICAL, ready.critical);
            trace_spool_measure(spool, SPOOL_ASSEMBLED_GROUPS, 1);
            trace_spool_measure(spool, SPOOL_ASSEMBLED_BYTES, group->bytes);
            trace_spool_measure(spool, SPOOL_STAGE_RESIDENCE_NS, now - group->started);
        }
        groups->rejected += !ready.spans;
        release_payload(groups, group);
        *group = (struct spool_group){0};
        groups->active--;
    }
    return ready;
}

void spool_groups_prune(struct spool_groups *groups, struct trace_spool *spool, uint64_t now, bool stopping)
{
    for (size_t i = 0; i < sizeof(groups->slots) / sizeof(groups->slots[0]); i++) {
        struct spool_group *group = &groups->slots[i];
        if (group->id && (stopping || now - group->updated >= GROUP_TTL_NS)) {
            if (group->spans) {
                trace_spool_drop(spool, stopping ? SPOOL_LOSS_SHUTDOWN : SPOOL_LOSS_STAGING_TTL,
                                json_object_array_length(group->spans));
                trace_spool_critical_loss(spool, stopping ? SPOOL_LOSS_SHUTDOWN : SPOOL_LOSS_STAGING_TTL,
                                          group->critical);
            }
            release_payload(groups, group);
            *group = (struct spool_group){0};
            groups->active--;
        }
    }
}
