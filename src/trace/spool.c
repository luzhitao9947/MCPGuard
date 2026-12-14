#define _POSIX_C_SOURCE 200809L
#include "trace_spool.h"
#include "protocol.h"
#include "trace.h"

#include <fcntl.h>
#include <limits.h>
#include <openssl/sha.h>
#include <sqlite3.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

#define SPOOL_DATABASE_BYTES (2U * 1024U * 1024U)
#define SPOOL_TOTAL_PAYLOAD_BYTES (512U * 1024U)
#define SPOOL_APPLICATION_ID 1296257875
#define WIRE_SPANS 64U
#define WIRE_BYTES (64U * 1024U)

const char *const trace_spool_loss_names[SPOOL_LOSS_COUNT] = {
    [SPOOL_LOSS_PRODUCER_QUEUE] = "producer_queue_full", [SPOOL_LOSS_STAGING] = "group_staging_full",
    [SPOOL_LOSS_GROUP_SPANS] = "group_span_limit", [SPOOL_LOSS_GROUP_BYTES] = "group_byte_limit",
    [SPOOL_LOSS_SPAN_FORMAT] = "span_serialization_limit", [SPOOL_LOSS_INCOMPLETE] = "group_incomplete",
    [SPOOL_LOSS_ALLOC] = "allocation_failure", [SPOOL_LOSS_ROWS] = "spool_row_limit",
    [SPOOL_LOSS_BYTES] = "spool_byte_limit", [SPOOL_LOSS_EVICTION] = "spool_priority_eviction",
    [SPOOL_LOSS_TRANSACTION] = "spool_transaction_failure", [SPOOL_LOSS_STAGING_TTL] = "group_staging_expired",
    [SPOOL_LOSS_SHUTDOWN] = "shutdown_loss",
};

const char *const trace_spool_stage_names[SPOOL_STAGE_COUNT] = {
    [SPOOL_ATTEMPT_SPANS] = "attempt_spans", [SPOOL_ATTEMPT_CRITICAL] = "attempt_critical_spans",
    [SPOOL_BUDGET_SPANS] = "budget_spans", [SPOOL_BUDGET_CRITICAL] = "budget_critical_spans",
    [SPOOL_ASSEMBLED_SPANS] = "assembled_spans",
    [SPOOL_ASSEMBLED_CRITICAL] = "assembled_critical_spans",
    [SPOOL_BUFFERED_CRITICAL] = "buffered_critical_spans",
    [SPOOL_OPENING_SPANS] = "opening_spans",
    [SPOOL_OPENING_CRITICAL] = "opening_critical_spans",
    [SPOOL_OPENING_UNCLASSIFIED] = "opening_unclassified_spans",
    [SPOOL_RECOVERED_UNKNOWN] = "recovered_unknown_spans",
    [SPOOL_CLAIMED_CRITICAL] = "claimed_critical_spans",
    [SPOOL_CLAIMED_UNCLASSIFIED] = "claimed_unclassified_spans",
    [SPOOL_REPLAYED_CRITICAL] = "replayed_critical_spans",
    [SPOOL_EXPIRED_SPANS] = "expired_spans",
    [SPOOL_EXPIRED_CRITICAL] = "expired_critical_spans",
    [SPOOL_CORRUPT_SPANS] = "corrupt_spans",
    [SPOOL_CORRUPT_CRITICAL] = "corrupt_critical_spans",
    [SPOOL_FULL_SPANS] = "fully_confirmed_spans",
    [SPOOL_FULL_CRITICAL] = "fully_confirmed_critical_spans",
    [SPOOL_PARTIAL_SPANS] = "partial_batch_spans",
    [SPOOL_PARTIAL_CRITICAL] = "partial_batch_critical_spans",
    [SPOOL_PARTIAL_CONFIRMED] = "partial_confirmed_spans",
    [SPOOL_UNKNOWN_SPANS] = "unknown_spans",
    [SPOOL_UNKNOWN_CRITICAL] = "unknown_critical_spans",
    [SPOOL_CONFIRMED_CRITICAL_MIN] = "confirmed_critical_min",
    [SPOOL_CONFIRMED_CRITICAL_MAX] = "confirmed_critical_max",
    [SPOOL_SERIALIZED_SPANS] = "serialized_spans", [SPOOL_SERIALIZED_BYTES] = "serialized_bytes",
    [SPOOL_ASSEMBLED_GROUPS] = "assembled_groups", [SPOOL_ASSEMBLED_BYTES] = "assembled_bytes",
    [SPOOL_BUFFERED_BYTES] = "buffered_bytes", [SPOOL_CLAIMED_GROUPS] = "claimed_groups",
    [SPOOL_CLAIMED_SPANS] = "claimed_spans", [SPOOL_CLAIMED_BYTES] = "claimed_bytes",
    [SPOOL_REPLAYED_GROUPS] = "replayed_groups", [SPOOL_REPLAYED_SPANS] = "replayed_spans",
    [SPOOL_PRODUCER_WAIT_NS] = "producer_wait_ns", [SPOOL_ASSEMBLY_NS] = "assembly_ns",
    [SPOOL_EXPORT_NS] = "export_ns", [SPOOL_EXPORT_BODY_BYTES] = "export_body_bytes",
    [SPOOL_STAGE_RESIDENCE_NS] = "group_residence_ns", [SPOOL_CLAIM_NS] = "claim_ns",
    [SPOOL_FINISH_NS] = "finish_ns", [SPOOL_REPLAYED_BYTES] = "replayed_bytes",
};

struct trace_spool {
    sqlite3 *db;
    int fd;
    unsigned rows;
    unsigned lifetime;
    uint64_t payload_limit;
    int64_t opened_wall;
    int64_t opening_id;
    uint64_t opened_mono;
    char journal[PATH_MAX];
    struct spool_health health;
};

static int64_t spool_seconds(const struct trace_spool *spool)
{
    return spool->opened_wall + (int64_t)((trace_now().mono_ns - spool->opened_mono) / UINT64_C(1000000000));
}

static void sample_disk(struct trace_spool *spool)
{
    struct stat file;
    uint64_t database = !fstat(spool->fd, &file) && file.st_size > 0 ? (uint64_t)file.st_size : 0;
    uint64_t journal = !lstat(spool->journal, &file) && S_ISREG(file.st_mode) && file.st_size > 0 ?
                       (uint64_t)file.st_size : 0;
    if (database > spool->health.database_peak) {
        spool->health.database_peak = database;
    }
    if (journal > spool->health.journal_peak) {
        spool->health.journal_peak = journal;
    }
    if (database + journal > spool->health.disk_peak) {
        spool->health.disk_peak = database + journal;
    }
}

static bool sql(struct trace_spool *spool, const char *statement)
{
    return sqlite3_exec(spool->db, statement, NULL, NULL, NULL) == SQLITE_OK;
}

static sqlite3_stmt *prepare(struct trace_spool *spool, const char *query)
{
    sqlite3_stmt *stmt = NULL;
    return sqlite3_prepare_v2(spool->db, query, -1, &stmt, NULL) == SQLITE_OK ? stmt : NULL;
}

static int64_t scalar(struct trace_spool *spool, const char *query)
{
    sqlite3_stmt *stmt = prepare(spool, query);
    int64_t value = stmt && sqlite3_step(stmt) == SQLITE_ROW ? sqlite3_column_int64(stmt, 0) : -1;
    sqlite3_finalize(stmt);
    return value;
}

static bool done(sqlite3_stmt *stmt)
{
    bool ok = stmt && sqlite3_step(stmt) == SQLITE_DONE;
    sqlite3_finalize(stmt);
    return ok;
}

static bool commit(struct trace_spool *spool, bool ok)
{
    sample_disk(spool);
    if (ok && sql(spool, "COMMIT")) {
        sample_disk(spool);
        return true;
    }
    spool->health.disk_full += sqlite3_errcode(spool->db) == SQLITE_FULL;
    sql(spool, "ROLLBACK");
    spool->health.errors++;
    return false;
}

static void refresh(struct trace_spool *spool)
{
    int64_t pending = scalar(spool, "SELECT count(*) FROM batches WHERE state=0");
    int64_t bytes = scalar(spool, "SELECT coalesce(sum(length(payload)),0) FROM batches");
    if (pending >= 0 && bytes >= 0) {
        spool->health.pending = (uint64_t)pending;
        spool->health.bytes = (uint64_t)bytes;
    } else {
        spool->health.errors++;
    }
}

struct expired_rows {
    uint64_t groups, spans, critical;
};

static void count_expiry(struct trace_spool *spool, struct expired_rows expired)
{
    spool->health.expired += expired.groups;
    spool->health.stages[SPOOL_EXPIRED_SPANS] += expired.spans;
    spool->health.stages[SPOOL_EXPIRED_CRITICAL] += expired.critical;
}

static bool expire(struct trace_spool *spool, struct expired_rows *expired)
{
    int64_t now = spool_seconds(spool);
    int64_t cutoff = now - spool->lifetime;
    /* Release the payload in the same update so a full page can still expire a row. */
    sqlite3_stmt *stmt = prepare(spool, "UPDATE batches SET state=6,payload=x'',sha=x''"
        " WHERE state=0 AND (created<=? OR created>?) RETURNING spans,critical_count");
    if (!stmt) {
        return false;
    }
    sqlite3_bind_int64(stmt, 1, cutoff);
    sqlite3_bind_int64(stmt, 2, now);
    int step;
    while ((step = sqlite3_step(stmt)) == SQLITE_ROW) {
        expired->groups++;
        expired->spans += (uint64_t)sqlite3_column_int64(stmt, 0);
        expired->critical += (uint64_t)sqlite3_column_int64(stmt, 1);
    }
    sqlite3_finalize(stmt);
    if (step != SQLITE_DONE) {
        return false;
    }
    stmt = prepare(spool, "UPDATE batches SET payload=x'',sha=x''"
        " WHERE state>=2 AND (created<=? OR created>?) AND length(payload)>0");
    if (stmt) {
        sqlite3_bind_int64(stmt, 1, cutoff);
        sqlite3_bind_int64(stmt, 2, now);
    }
    return done(stmt);
}

struct trace_spool *trace_spool_open(const char *path, unsigned rows, unsigned lifetime,
                                   unsigned database_kib, unsigned payload_kib)
{
    struct trace_spool *spool = calloc(1, sizeof(*spool));
    if (!spool) {
        return NULL;
    }
    spool->fd = open(path, O_RDWR | O_CREAT | O_CLOEXEC | O_NOFOLLOW, 0600);
    spool->rows = rows;
    spool->lifetime = lifetime;
    spool->payload_limit = (uint64_t)payload_kib * 1024;
    struct trace_clock clock = trace_now();
    spool->opened_wall = (int64_t)(clock.wall_ns / UINT64_C(1000000000));
    spool->opened_mono = clock.mono_ns;
    int journal_path = snprintf(spool->journal, sizeof(spool->journal), "%s-journal", path);
    struct stat info;
    if (journal_path < 0 || (size_t)journal_path >= sizeof(spool->journal) ||
        spool->fd < 0 || fstat(spool->fd, &info) || !S_ISREG(info.st_mode) ||
        info.st_uid != geteuid() || (info.st_mode & 077) || info.st_nlink != 1 ||
        info.st_size > SPOOL_DATABASE_BYTES || info.st_size > (int64_t)database_kib * 1024 ||
        spool->payload_limit > SPOOL_TOTAL_PAYLOAD_BYTES || flock(spool->fd, LOCK_EX | LOCK_NB) ||
        sqlite3_open_v2(path, &spool->db, SQLITE_OPEN_READWRITE | SQLITE_OPEN_PRIVATECACHE |
                        SQLITE_OPEN_NOFOLLOW, NULL) != SQLITE_OK) {
        trace_spool_close(spool);
        return NULL;
    }
    sqlite3_busy_timeout(spool->db, 25);
    int64_t owner = scalar(spool, "PRAGMA application_id");
    int64_t version = scalar(spool, "PRAGMA user_version");
    char set_pages[48];
    snprintf(set_pages, sizeof(set_pages), "PRAGMA max_page_count=%u", database_kib / 4);
    if ((owner != SPOOL_APPLICATION_ID &&
         (owner != 0 || scalar(spool, "SELECT count(*) FROM sqlite_schema") != 0)) ||
        (owner == SPOOL_APPLICATION_ID && (version < 1 || version > 4)) ||
        !sql(spool, "PRAGMA trusted_schema=OFF; PRAGMA page_size=4096; PRAGMA journal_mode=DELETE;"
                    "PRAGMA synchronous=FULL; PRAGMA temp_store=MEMORY; PRAGMA cache_size=-256;"
                    "PRAGMA cache_spill=OFF; PRAGMA secure_delete=ON;") ||
        scalar(spool, "SELECT journal_mode='delete' FROM pragma_journal_mode") != 1 ||
        scalar(spool, "PRAGMA page_size") != 4096 || scalar(spool, set_pages) != (int64_t)(database_kib / 4) ||
        !sql(spool, "BEGIN IMMEDIATE; PRAGMA application_id=1296257875;"
                    "CREATE TABLE IF NOT EXISTS batches(id INTEGER PRIMARY KEY AUTOINCREMENT,"
                    "created INTEGER NOT NULL, important INTEGER NOT NULL, state INTEGER NOT NULL,"
                    "confirmed INTEGER, spans INTEGER NOT NULL, payload BLOB NOT NULL, sha BLOB NOT NULL, wire_id INTEGER);"
                    "CREATE TABLE IF NOT EXISTS deliveries(id INTEGER PRIMARY KEY, created INTEGER NOT NULL,"
                    "state INTEGER NOT NULL, groups INTEGER NOT NULL, spans INTEGER NOT NULL, confirmed INTEGER);") ||
        (owner == SPOOL_APPLICATION_ID && version < 3 && !sql(spool, "ALTER TABLE batches ADD COLUMN wire_id INTEGER")) ||
        ((owner == 0 || version < 4) && !sql(spool, "ALTER TABLE batches ADD COLUMN critical_count INTEGER"
             " CHECK(critical_count BETWEEN 0 AND spans)")) ||
        !sql(spool, "PRAGMA user_version=4")) {
        trace_spool_close(spool);
        return NULL;
    }
    /* A pre-v4 priority bit cannot recover the number of critical spans. */
    int64_t opening = scalar(spool, "SELECT coalesce(sum(spans),0) FROM batches WHERE state=0");
    int64_t critical = scalar(spool, "SELECT coalesce(sum(critical_count),0) FROM batches WHERE state=0");
    int64_t legacy = scalar(spool, "SELECT coalesce(sum(spans),0) FROM batches WHERE state=0 AND critical_count IS NULL");
    int64_t interrupted = scalar(spool, "SELECT coalesce(sum(spans),0) FROM batches WHERE state=1");
    if (opening < 0 || critical < 0 || legacy < 0 || interrupted < 0 ||
        !sql(spool, "UPDATE batches SET state=4 WHERE state=1 AND wire_id IS NULL")) {
        trace_spool_close(spool);
        return NULL;
    }
    spool->health.unknown = (uint64_t)sqlite3_changes(spool->db);
    bool recovered = sql(spool, "UPDATE batches SET state=4 WHERE state=1; UPDATE deliveries SET state=4 WHERE state=1");
    uint64_t unknown = recovered ? (uint64_t)sqlite3_changes(spool->db) : 0;
    if (!commit(spool, recovered)) {
        trace_spool_close(spool);
        return NULL;
    }
    spool->health.unknown += unknown;
    spool->health.stages[SPOOL_OPENING_SPANS] = (uint64_t)opening;
    spool->health.stages[SPOOL_OPENING_CRITICAL] = (uint64_t)critical;
    spool->health.stages[SPOOL_OPENING_UNCLASSIFIED] = (uint64_t)legacy;
    spool->health.stages[SPOOL_RECOVERED_UNKNOWN] = (uint64_t)interrupted;
    /* AUTOINCREMENT keeps rows created after opening above the recovery boundary. */
    spool->opening_id = scalar(spool, "SELECT coalesce(max(id),0) FROM batches");
    if (spool->opening_id < 0) {
        trace_spool_close(spool);
        return NULL;
    }
    refresh(spool);
    return spool;
}

void trace_spool_close(struct trace_spool *spool)
{
    if (spool) {
        sqlite3_close(spool->db);
        if (spool->fd >= 0) {
            close(spool->fd);
        }
        free(spool);
    }
}

enum room { ROOM_ERROR, ROOM_ROWS, ROOM_BYTES, ROOM_AVAILABLE };

struct room_usage {
    int64_t rows, bytes;
};

static enum room make_room(struct trace_spool *spool, struct room_usage *usage, size_t bytes,
                           bool important, int64_t evict_through, uint64_t *dropped)
{
    while (usage->rows >= spool->rows || (uint64_t)usage->bytes + bytes > spool->payload_limit) {
        sqlite3_stmt *victim = prepare(spool, "SELECT id,state,length(payload),spans FROM batches"
            " WHERE id<=? AND (state>=2 OR (? AND state=0 AND important=0)) ORDER BY state<2,id LIMIT 1");
        if (victim) {
            sqlite3_bind_int64(victim, 1, evict_through);
            sqlite3_bind_int(victim, 2, important);
        }
        int step = victim ? sqlite3_step(victim) : SQLITE_ERROR;
        bool found = step == SQLITE_ROW;
        int64_t id = found ? sqlite3_column_int64(victim, 0) : 0;
        int64_t length = found ? sqlite3_column_int64(victim, 2) : 0;
        bool queued = found && sqlite3_column_int(victim, 1) == 0;
        int spans = found ? sqlite3_column_int(victim, 3) : 0;
        sqlite3_finalize(victim);
        if (!found) {
            return step != SQLITE_DONE ? ROOM_ERROR : usage->rows >= spool->rows ? ROOM_ROWS : ROOM_BYTES;
        }
        sqlite3_stmt *erase = prepare(spool, "DELETE FROM batches WHERE id=?");
        if (erase) {
            sqlite3_bind_int64(erase, 1, id);
        }
        if (!done(erase) || sqlite3_changes(spool->db) != 1) {
            return ROOM_ERROR;
        }
        if (queued && spans > 0) {
            *dropped += (uint64_t)spans;
        }
        usage->rows--;
        usage->bytes -= length;
    }
    return ROOM_AVAILABLE;
}

static enum spool_loss_reason insert_item(struct trace_spool *spool, struct spool_ingest item,
                                           struct room_usage *usage, int64_t evict_through, uint64_t *evictions)
{
    size_t bytes = 0;
    size_t count = json_object_array_length(item.spans);
    const char *payload = json_object_to_json_string_length(item.spans, JSON_C_TO_STRING_PLAIN, &bytes);
    if (!count || count > TRACE_SPOOL_BATCH) {
        return SPOOL_LOSS_GROUP_SPANS;
    }
    if (!payload || bytes > TRACE_SPOOL_PAYLOAD_BYTES) {
        return payload ? SPOOL_LOSS_GROUP_BYTES : SPOOL_LOSS_ALLOC;
    }
    for (size_t i = 0; i < count; i++) {
        size_t length = 0;
        json_object *span = json_object_array_get_idx(item.spans, i);
        if (!json_object_is_type(span, json_type_object) ||
            !json_object_to_json_string_length(span, JSON_C_TO_STRING_PLAIN, &length) || length > TRACE_SPOOL_SPAN_BYTES) {
            return SPOOL_LOSS_SPAN_FORMAT;
        }
    }
    unsigned char digest[SHA256_DIGEST_LENGTH];
    if (!SHA256((const unsigned char *)payload, bytes, digest)) {
        return SPOOL_LOSS_ALLOC;
    }
    if (!sql(spool, "SAVEPOINT ingest_group")) {
        return SPOOL_LOSS_TRANSACTION;
    }
    uint64_t removed = 0;
    /* A failed savepoint must leave the next item with the original budget. */
    struct room_usage next = *usage;
#if SQLITE_VERSION_NUMBER >= 3037000
    sqlite3_int64 changes = sqlite3_total_changes64(spool->db);
#endif
    enum room room = make_room(spool, &next, bytes, item.important, evict_through, &removed);
    if (room != ROOM_AVAILABLE) {
        if (room == ROOM_ERROR || !sql(spool, "ROLLBACK TO ingest_group; RELEASE ingest_group")) {
            return SPOOL_LOSS_TRANSACTION;
        }
        return room == ROOM_ROWS ? SPOOL_LOSS_ROWS : SPOOL_LOSS_BYTES;
    }
    sqlite3_stmt *stmt = prepare(spool, "INSERT INTO batches(created,important,state,spans,payload,sha,critical_count)"
        " VALUES(?,?,0,?,?,?,?)");
    if (stmt) {
        sqlite3_bind_int64(stmt, 1, spool_seconds(spool));
        sqlite3_bind_int(stmt, 2, item.important);
        sqlite3_bind_int(stmt, 3, (int)count);
        sqlite3_bind_blob(stmt, 4, payload, (int)bytes, SQLITE_STATIC);
        sqlite3_bind_blob(stmt, 5, digest, sizeof(digest), SQLITE_STATIC);
        sqlite3_bind_int(stmt, 6, (int)item.critical);
    }
    if (!done(stmt) || sqlite3_changes(spool->db) != 1 || !sql(spool, "RELEASE ingest_group")) {
        return SPOOL_LOSS_TRANSACTION;
    }
    /* Unexpected secondary writes must not invalidate the transaction-local budget. */
#if SQLITE_VERSION_NUMBER >= 3037000
    if (sqlite3_total_changes64(spool->db) - changes != usage->rows - next.rows + 1) {
        return SPOOL_LOSS_TRANSACTION;
    }
#else
    if (scalar(spool, "SELECT count(*) FROM batches") != next.rows + 1 ||
        scalar(spool, "SELECT coalesce(sum(length(payload)),0) FROM batches") != next.bytes + (int64_t)bytes) {
        return SPOOL_LOSS_TRANSACTION;
    }
#endif
    usage->rows = next.rows + 1;
    usage->bytes = next.bytes + (int64_t)bytes;
    *evictions += removed;
    return SPOOL_LOSS_COUNT;
}

size_t trace_spool_store_batch(struct trace_spool *spool, const struct spool_ingest *items, size_t count)
{
    if (!count || count > TRACE_SPOOL_INGEST_MAX) {
        return 0;
    }
    uint64_t started = trace_now().mono_ns;
    enum spool_loss_reason outcomes[TRACE_SPOOL_INGEST_MAX];
    struct expired_rows expired = {0};
    uint64_t evictions = 0;
    bool began = sql(spool, "BEGIN IMMEDIATE");
    /* A group buffered in this transaction must still exist when it commits. */
    int64_t evict_through = began ? scalar(spool, "SELECT coalesce(max(id),0) FROM batches") : -1;
    bool ok = evict_through >= 0 && expire(spool, &expired);
    struct room_usage usage = {0};
    if (ok) {
        usage.rows = scalar(spool, "SELECT count(*) FROM batches");
        usage.bytes = scalar(spool, "SELECT coalesce(sum(length(payload)),0) FROM batches");
        ok = usage.rows >= 0 && usage.bytes >= 0;
    }
    for (size_t i = 0; i < count; i++) {
        outcomes[i] = ok ? insert_item(spool, items[i], &usage, evict_through, &evictions) : SPOOL_LOSS_TRANSACTION;
        ok = ok && outcomes[i] != SPOOL_LOSS_TRANSACTION;
    }
    bool committed = began ? commit(spool, ok) : false;
    if (!began) {
        spool->health.errors++;
    }
    if (committed) {
        spool->health.store_transactions++;
        count_expiry(spool, expired);
        trace_spool_drop(spool, SPOOL_LOSS_EVICTION, (size_t)evictions);
    }
    size_t stored = 0;
    for (size_t i = 0; i < count; i++) {
        size_t spans = json_object_array_length(items[i].spans);
        enum spool_loss_reason reason = outcomes[i];
        if (reason == SPOOL_LOSS_COUNT && committed) {
            spool->health.buffered_spans += spans;
            spool->health.stages[SPOOL_BUFFERED_CRITICAL] += items[i].critical;
            spool->health.stages[SPOOL_BUFFERED_BYTES] += items[i].bytes;
            stored++;
        } else {
            if (!committed && (reason == SPOOL_LOSS_COUNT || reason == SPOOL_LOSS_ROWS || reason == SPOOL_LOSS_BYTES)) {
                reason = SPOOL_LOSS_TRANSACTION;
            }
            trace_spool_drop(spool, reason, spans);
            trace_spool_critical_loss(spool, reason, items[i].critical);
        }
    }
    spool->health.store_us += (trace_now().mono_ns - started) / 1000;
    refresh(spool);
    return stored;
}

void trace_spool_drop(struct trace_spool *spool, enum spool_loss_reason reason, size_t spans)
{
    spool->health.dropped += spans;
    spool->health.loss_spans[reason] += spans;
}

void trace_spool_critical_loss(struct trace_spool *spool, enum spool_loss_reason reason, size_t count)
{
    spool->health.critical_losses[reason] += count;
}

void trace_spool_measure(struct trace_spool *spool, enum spool_stage stage, uint64_t amount)
{
    spool->health.stages[stage] += amount;
}

void trace_spool_prune(struct trace_spool *spool)
{
    if (!sql(spool, "BEGIN IMMEDIATE")) {
        spool->health.errors++;
        return;
    }
    struct expired_rows expired = {0};
    if (commit(spool, expire(spool, &expired))) {
        count_expiry(spool, expired);
    }
    refresh(spool);
}

static bool update(struct trace_spool *spool, int64_t id, int state, size_t confirmed)
{
    sqlite3_stmt *stmt = prepare(spool, "UPDATE batches SET state=?,confirmed=? WHERE id=?");
    if (stmt) {
        sqlite3_bind_int(stmt, 1, state);
        if (state == SPOOL_CONFIRMED || state == SPOOL_PARTIAL) {
            sqlite3_bind_int(stmt, 2, (int)confirmed);
        }
        sqlite3_bind_int64(stmt, 3, id);
    }
    return done(stmt);
}

static json_object *validated_payload(sqlite3_stmt *stmt)
{
    int count = sqlite3_column_int(stmt, 1);
    const void *payload = sqlite3_column_blob(stmt, 2), *saved = sqlite3_column_blob(stmt, 3);
    int bytes = sqlite3_column_bytes(stmt, 2);
    unsigned char digest[SHA256_DIGEST_LENGTH];
    if (count <= 0 || count > (int)TRACE_SPOOL_BATCH || bytes <= 0 || bytes > (int)TRACE_SPOOL_PAYLOAD_BYTES ||
        !payload || !saved || sqlite3_column_bytes(stmt, 3) != SHA256_DIGEST_LENGTH ||
        !SHA256(payload, (size_t)bytes, digest) || memcmp(digest, saved, sizeof(digest))) {
        return NULL;
    }
    json_object *spans = mcp_parse(payload, (size_t)bytes);
    if (!json_object_is_type(spans, json_type_array) || json_object_array_length(spans) != (size_t)count) {
        json_object_put(spans);
        return NULL;
    }
    return spans;
}

static bool write_delivery(struct trace_spool *spool, const int64_t *rows, size_t count, size_t spans)
{
    sqlite3_stmt *prune = prepare(spool, "DELETE FROM deliveries WHERE state>=2 AND id NOT IN"
        " (SELECT id FROM deliveries WHERE state>=2 ORDER BY id DESC LIMIT ?)");
    if (prune) {
        sqlite3_bind_int(prune, 1, (int)spool->rows - 1);
    }
    if (!done(prune)) {
        return false;
    }
    int64_t used = scalar(spool, "SELECT count(*) FROM deliveries");
    if (used < 0 || used >= spool->rows) {
        return false;
    }
    sqlite3_stmt *ledger = prepare(spool, "INSERT INTO deliveries(id,created,state,groups,spans) VALUES(?,?,1,?,?)");
    if (ledger) {
        sqlite3_bind_int64(ledger, 1, rows[0]);
        sqlite3_bind_int64(ledger, 2, spool_seconds(spool));
        sqlite3_bind_int(ledger, 3, (int)count);
        sqlite3_bind_int(ledger, 4, (int)spans);
    }
    if (!done(ledger)) {
        return false;
    }
    for (size_t i = 0; i < count; i++) {
        sqlite3_stmt *claim = prepare(spool, "UPDATE batches SET state=1,wire_id=? WHERE id=? AND state=0");
        if (claim) {
            sqlite3_bind_int64(claim, 1, rows[0]);
            sqlite3_bind_int64(claim, 2, rows[i]);
        }
        if (!done(claim) || sqlite3_changes(spool->db) != 1) {
            return false;
        }
    }
    return true;
}

struct spool_batch trace_spool_claim(struct trace_spool *spool, unsigned max_groups)
{
    return trace_spool_claim_policy(spool, max_groups, false);
}

struct spool_batch trace_spool_claim_policy(struct trace_spool *spool, unsigned max_groups, bool critical_single)
{
    struct spool_batch batch = {0};
    if (!sql(spool, "BEGIN IMMEDIATE")) {
        spool->health.errors++;
        return batch;
    }
    struct expired_rows expired = {0};
    size_t damaged_spans = 0, damaged_critical = 0, replayed_critical = 0;
    bool ok = expire(spool, &expired);
    sqlite3_stmt *stmt = ok ? prepare(spool, "SELECT id,spans,payload,sha,important,critical_count FROM batches"
        " WHERE state=0 ORDER BY important DESC,id LIMIT 8") : NULL;
    int64_t rows[TRACE_SPOOL_WIRE_GROUPS_MAX], corrupt[TRACE_SPOOL_WIRE_GROUPS_MAX];
    size_t count = 0, damaged = 0, bytes = 0, total = 0;
    size_t replayed_groups = 0, replayed_spans = 0, replayed_bytes = 0;
    int step = SQLITE_DONE;
    ok = stmt != NULL;
    while (ok && count < max_groups && (step = sqlite3_step(stmt)) == SQLITE_ROW) {
        json_object *spans = validated_payload(stmt);
        size_t critical = (size_t)sqlite3_column_int(stmt, 5);
        if (!spans) {
            damaged_spans += (size_t)sqlite3_column_int(stmt, 1);
            damaged_critical += critical;
            corrupt[damaged++] = sqlite3_column_int64(stmt, 0);
            continue;
        }
        size_t size = (size_t)sqlite3_column_bytes(stmt, 2), length = json_object_array_length(spans);
        if (total + length > WIRE_SPANS || bytes + size > WIRE_BYTES) {
            json_object_put(spans);
            break;
        }
        if (!batch.spans) {
            batch.spans = json_object_new_array_ext((int)length);
        }
        ok = batch.spans != NULL;
        for (size_t i = 0; ok && i < length; i++) {
            json_object *entry = json_object_get(json_object_array_get_idx(spans, i));
            ok = !json_object_array_add(batch.spans, entry);
            if (!ok) {
                json_object_put(entry);
            }
        }
        json_object_put(spans);
        int64_t id = sqlite3_column_int64(stmt, 0);
        rows[count++] = id;
        batch.critical += critical;
        if (sqlite3_column_type(stmt, 5) == SQLITE_NULL) {
            batch.unclassified += length;
        }
        if (id <= spool->opening_id) {
            replayed_critical += critical;
            replayed_groups++;
            replayed_spans += length;
            replayed_bytes += size;
        }
        bytes += size;
        total += length;
        /* Priority order puts all critical groups before the ordinary tail. */
        if (critical_single && sqlite3_column_int(stmt, 4)) {
            break;
        }
    }
    sqlite3_finalize(stmt);
    ok = ok && (step == SQLITE_ROW || step == SQLITE_DONE);
    for (size_t i = 0; ok && i < damaged; i++) {
        ok = update(spool, corrupt[i], SPOOL_DROPPED, 0);
    }
    if (ok && count) {
        batch.id = rows[0];
        batch.groups = count;
        ok = write_delivery(spool, rows, count, total);
    }
    if (!commit(spool, ok)) {
        json_object_put(batch.spans);
        batch = (struct spool_batch){0};
    } else {
        count_expiry(spool, expired);
        spool->health.stages[SPOOL_CORRUPT_SPANS] += damaged_spans;
        spool->health.stages[SPOOL_CORRUPT_CRITICAL] += damaged_critical;
        spool->health.stages[SPOOL_CLAIMED_CRITICAL] += batch.critical;
        spool->health.stages[SPOOL_CLAIMED_UNCLASSIFIED] += batch.unclassified;
        spool->health.stages[SPOOL_REPLAYED_CRITICAL] += replayed_critical;
        spool->health.corrupt += damaged;
        spool->health.stages[SPOOL_CLAIMED_GROUPS] += count;
        spool->health.stages[SPOOL_CLAIMED_SPANS] += total;
        spool->health.stages[SPOOL_CLAIMED_BYTES] += bytes;
        spool->health.stages[SPOOL_REPLAYED_GROUPS] += replayed_groups;
        spool->health.stages[SPOOL_REPLAYED_SPANS] += replayed_spans;
        spool->health.stages[SPOOL_REPLAYED_BYTES] += replayed_bytes;
    }
    refresh(spool);
    return batch;
}

void trace_spool_finish(struct trace_spool *spool, int64_t id, enum spool_result result, size_t confirmed)
{
    if (!sql(spool, "BEGIN IMMEDIATE")) {
        spool->health.errors++;
        return;
    }
    sqlite3_stmt *ledger = prepare(spool, "UPDATE deliveries SET state=?,confirmed=? WHERE id=? AND state=1");
    if (ledger) {
        sqlite3_bind_int(ledger, 1, result);
        if (result == SPOOL_CONFIRMED || result == SPOOL_PARTIAL) {
            sqlite3_bind_int(ledger, 2, (int)confirmed);
        }
        sqlite3_bind_int64(ledger, 3, id);
    }
    bool ready = done(ledger) && sqlite3_changes(spool->db) == 1;
    sqlite3_stmt *members = ready ? prepare(spool, "UPDATE batches SET state=?,confirmed=CASE"
        " WHEN ?=2 THEN spans WHEN ?=3 AND (SELECT groups FROM deliveries WHERE id=?)=1 THEN ? END"
        " WHERE wire_id=? AND state=1") : NULL;
    if (members) {
        sqlite3_bind_int(members, 1, result);
        sqlite3_bind_int(members, 2, result);
        sqlite3_bind_int(members, 3, result);
        sqlite3_bind_int64(members, 4, id);
        sqlite3_bind_int(members, 5, (int)confirmed);
        sqlite3_bind_int64(members, 6, id);
    }
    if (!commit(spool, done(members))) {
        return;
    }
    spool->health.unknown += result == SPOOL_UNKNOWN;
    spool->health.partial += result == SPOOL_PARTIAL;
}

struct spool_health trace_spool_health(const struct trace_spool *spool)
{
    return spool->health;
}
