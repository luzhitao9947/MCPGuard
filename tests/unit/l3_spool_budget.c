#define _POSIX_C_SOURCE 200809L
#include "trace.h"

#include <assert.h>
#include <inttypes.h>
#include <sqlite3.h>
#include <stdio.h>
#include <string.h>

/* Link with --wrap only in this single-threaded, disposable SQLite fixture. */
static sqlite3_stmt *budget_query;
static uint64_t budget_started, budget_ns, budget_reads;

int __real_sqlite3_prepare_v2(sqlite3 *, const char *, int, sqlite3_stmt **, const char **);
int __real_sqlite3_finalize(sqlite3_stmt *);

int __wrap_sqlite3_prepare_v2(sqlite3 *db, const char *query, int bytes, sqlite3_stmt **stmt, const char **tail)
{
    bool measured = !sqlite3_get_autocommit(db) &&
        (!strcmp(query, "SELECT count(*) FROM batches") ||
         !strcmp(query, "SELECT coalesce(sum(length(payload)),0) FROM batches"));
    if (measured) {
        budget_started = trace_now().mono_ns;
    }
    int result = __real_sqlite3_prepare_v2(db, query, bytes, stmt, tail);
    if (measured && result == SQLITE_OK) {
        budget_query = *stmt;
    }
    return result;
}

int __wrap_sqlite3_finalize(sqlite3_stmt *stmt)
{
    bool measured = stmt && stmt == budget_query;
    int result = __real_sqlite3_finalize(stmt);
    if (measured) {
        budget_ns += trace_now().mono_ns - budget_started;
        budget_reads++;
        budget_query = NULL;
    }
    return result;
}

static struct spool_ingest group(int size, bool important)
{
    char text[901];
    assert(size > 0 && size < (int)sizeof(text));
    memset(text, 'a', (size_t)size);
    text[size] = '\0';
    json_object *spans = json_object_new_array();
    json_object *item = json_object_new_object();
    json_object_object_add(item, "label", json_object_new_string(text));
    assert(!json_object_array_add(spans, item));
    size_t bytes = 0;
    assert(json_object_to_json_string_length(spans, JSON_C_TO_STRING_PLAIN, &bytes));
    return (struct spool_ingest){spans, important, bytes, important ? 1U : 0U};
}

static void full_window(unsigned width)
{
    char path[32];
    snprintf(path, sizeof(path), "full-%u.sqlite", width);
    struct trace_spool *spool = trace_spool_open(path, 128, 3600, 2048, 512);
    assert(spool && trace_spool_health(spool).pending == 0);
    struct spool_ingest items[TRACE_SPOOL_INGEST_MAX];
    for (size_t i = 0; i < TRACE_SPOOL_INGEST_MAX; i++) {
        items[i] = group(420, false);
    }
    for (size_t i = 0; i < 8; i++) {
        assert(trace_spool_store_batch(spool, items, 16) == 16);
    }
    assert(trace_spool_health(spool).pending == 128);
    budget_ns = 0;
    budget_reads = 0;
    uint64_t start = trace_now().mono_ns;
    for (size_t i = 0; i < 64; i++) {
        assert(trace_spool_store_batch(spool, items, width) == 0);
    }
    uint64_t elapsed = trace_now().mono_ns - start;
    struct spool_health health = trace_spool_health(spool);
    assert(health.pending == 128 && !health.errors && health.loss_spans[SPOOL_LOSS_ROWS] == 64 * width);
    printf("{\"width\":%u,\"transactions\":64,\"rejected_groups\":%u,\"room_budget_queries\":%" PRIu64
           ",\"room_query_ns\":%" PRIu64 ",\"store_call_ns\":%" PRIu64 "}\n",
           width, 64 * width, budget_reads, budget_ns, elapsed);
    for (size_t i = 0; i < TRACE_SPOOL_INGEST_MAX; i++) {
        json_object_put(items[i].spans);
    }
    trace_spool_close(spool);
}

static void protected_rows(void)
{
    struct trace_spool *spool = trace_spool_open("protected.sqlite", 4, 3600, 2048, 512);
    struct spool_ingest plain = group(120, false), urgent = group(360, true);
    struct spool_ingest old[] = {plain, plain, plain};
    struct spool_ingest next[] = {plain, urgent, urgent, urgent, urgent};
    assert(spool && trace_spool_store_batch(spool, old, 3) == 3);
    assert(trace_spool_store_batch(spool, next, 5) == 4);
    struct spool_health health = trace_spool_health(spool);
    assert(health.pending == 4 && health.bytes == plain.bytes + 3 * urgent.bytes);
    assert(health.loss_spans[SPOOL_LOSS_ROWS] == 1 && health.loss_spans[SPOOL_LOSS_EVICTION] == 3);
    json_object_put(plain.spans);
    json_object_put(urgent.spans);
    trace_spool_close(spool);
}

static void savepoint_and_transaction_rollback(void)
{
    const char *path = "rollback.sqlite";
    struct trace_spool *spool = trace_spool_open(path, 8, 3600, 2048, 1);
    struct spool_ingest plain = group(180, false), urgent = group(720, true);
    struct spool_ingest too_large = group(450, true), replacement = group(210, true);
    struct spool_ingest seed[] = {plain, urgent};
    struct spool_ingest next[] = {too_large, replacement};
    assert(spool && trace_spool_store_batch(spool, seed, 2) == 2);
    /* The first item deletes an ordinary row but cannot fit; the second must see the restored row. */
    assert(trace_spool_store_batch(spool, next, 2) == 1);
    struct spool_health health = trace_spool_health(spool);
    assert(health.loss_spans[SPOOL_LOSS_BYTES] == 1 && health.loss_spans[SPOOL_LOSS_EVICTION] == 1);
    assert(health.pending == 2 && health.bytes == urgent.bytes + replacement.bytes);
    struct spool_batch batch = trace_spool_claim(spool, 2);
    assert(batch.id && json_object_array_length(batch.spans) == 2);
    trace_spool_finish(spool, batch.id, SPOOL_CONFIRMED, 2);
    json_object_put(batch.spans);
    sqlite3 *writer = NULL;
    assert(sqlite3_open(path, &writer) == SQLITE_OK);
    assert(sqlite3_exec(writer, "CREATE TRIGGER test_abort BEFORE INSERT ON batches WHEN NEW.important=1 "
        "BEGIN SELECT RAISE(ABORT,'forced failure'); END", NULL, NULL, NULL) == SQLITE_OK);
    assert(trace_spool_store_batch(spool, seed, 2) == 0);
    health = trace_spool_health(spool);
    assert(health.loss_spans[SPOOL_LOSS_TRANSACTION] == 2 && health.pending == 0);
    assert(health.bytes == urgent.bytes + replacement.bytes);
    assert(sqlite3_exec(writer, "DROP TRIGGER test_abort", NULL, NULL, NULL) == SQLITE_OK);
    sqlite3_close(writer);
    assert(trace_spool_store_batch(spool, seed, 2) == 2);
    health = trace_spool_health(spool);
    assert(health.pending == 2 && health.bytes == plain.bytes + urgent.bytes);
    json_object_put(plain.spans);
    json_object_put(urgent.spans);
    json_object_put(too_large.spans);
    json_object_put(replacement.spans);
    trace_spool_close(spool);
}

int main(void)
{
    protected_rows();
    savepoint_and_transaction_rollback();
    full_window(1);
    full_window(4);
    full_window(16);
    return 0;
}
