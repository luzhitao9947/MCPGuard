#define _POSIX_C_SOURCE 200809L
#include "operation_ledger.h"

#include <fcntl.h>
#include <string.h>
#include <sys/file.h>
#include <sys/stat.h>
#include <unistd.h>

#define LEDGER_TABLE "operation_ledger_v1"
#define LEDGER_MAX_ROWS "1024"
#define LEDGER_BUSY_MS 25

int operation_ledger_open(sqlite3 *db)
{
    const char *path = sqlite3_db_filename(db, "main");
    int fd = path ? open(path, O_RDONLY | O_CLOEXEC | O_NOFOLLOW) : -1;
    if (fd < 0) {
        return -1;
    }
    struct stat info;
    if (fstat(fd, &info) || !S_ISREG(info.st_mode) || flock(fd, LOCK_EX | LOCK_NB) ||
        sqlite3_exec(db, "BEGIN IMMEDIATE;"
        "CREATE TABLE IF NOT EXISTS " LEDGER_TABLE "("
        "operation_key TEXT PRIMARY KEY CHECK(length(operation_key)=64),"
        "scope TEXT NOT NULL CHECK(length(scope)=64),"
        "state INTEGER NOT NULL CHECK(state BETWEEN 1 AND 5));"
        "UPDATE " LEDGER_TABLE " SET state=2 WHERE state=1;COMMIT;",
        NULL, NULL, NULL) != SQLITE_OK) {
        close(fd);
        return -1;
    }
    return fd;
}

static const char *existing(sqlite3 *db, const struct operation_entry *entry)
{
    sqlite3_stmt *query = NULL;
    if (sqlite3_prepare_v2(db, "SELECT scope FROM " LEDGER_TABLE " WHERE operation_key=?", -1, &query, NULL) != SQLITE_OK) {
        return "operation_ledger_unavailable";
    }
    const char *reason = "operation_ledger_unavailable";
    if (sqlite3_bind_text(query, 1, entry->key, -1, SQLITE_STATIC) == SQLITE_OK) {
        int result = sqlite3_step(query);
        if (result == SQLITE_ROW) {
            const unsigned char *scope = sqlite3_column_text(query, 0);
            reason = scope && !strcmp((const char *)scope, entry->scope) ? "operation_already_recorded" : "operation_scope_conflict";
        } else if (result == SQLITE_DONE) {
            reason = "operation_ledger_full";
        }
    }
    sqlite3_finalize(query);
    return reason;
}

const char *operation_ledger_record(sqlite3 *db, const struct operation_entry *entry)
{
    bool permit = entry->state == OPERATION_PERMITTED;
    const char *sql = permit ?
        "INSERT OR IGNORE INTO " LEDGER_TABLE "(operation_key,scope,state) "
        "SELECT ?1,?2,?3 WHERE (SELECT count(*) FROM " LEDGER_TABLE ")<" LEDGER_MAX_ROWS :
        "UPDATE " LEDGER_TABLE " SET state=?3 WHERE operation_key=?1 AND scope=?2 AND state=1";
    sqlite3_stmt *statement = NULL;
    bool ok = sqlite3_busy_timeout(db, LEDGER_BUSY_MS) == SQLITE_OK &&
        sqlite3_prepare_v2(db, sql, -1, &statement, NULL) == SQLITE_OK &&
        sqlite3_bind_text(statement, 1, entry->key, -1, SQLITE_STATIC) == SQLITE_OK &&
        sqlite3_bind_text(statement, 2, entry->scope, -1, SQLITE_STATIC) == SQLITE_OK &&
        sqlite3_bind_int(statement, 3, entry->state) == SQLITE_OK && sqlite3_step(statement) == SQLITE_DONE;
    sqlite3_finalize(statement);
    const char *reason = !ok ? "operation_ledger_unavailable" : NULL;
    if (ok && sqlite3_changes(db) != 1) {
        reason = permit ? existing(db, entry) : "operation_ledger_unavailable";
    }
    sqlite3_busy_timeout(db, 0);
    return reason;
}
