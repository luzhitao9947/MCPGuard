#include "control_audit.h"

#include <json-c/json.h>
#include <sqlite3.h>
#include <stddef.h>

bool control_audit_open(sqlite3 *db)
{
    return sqlite3_exec(db, "CREATE TABLE IF NOT EXISTS route_control_audit_v1("
                           "seq INTEGER PRIMARY KEY, ticket INTEGER NOT NULL, operation TEXT NOT NULL, "
                           "actor TEXT NOT NULL, outcome TEXT NOT NULL, recorded_at TEXT DEFAULT CURRENT_TIMESTAMP);"
                           "CREATE TRIGGER IF NOT EXISTS route_control_audit_trim_v1 "
                           "AFTER INSERT ON route_control_audit_v1 BEGIN "
                           "DELETE FROM route_control_audit_v1 WHERE seq <= new.seq - 4096; END;",
                        NULL, NULL, NULL) == SQLITE_OK;
}

bool control_audit_last_ticket(sqlite3 *db, uint64_t *last_ticket)
{
    sqlite3_stmt *stmt = NULL;
    bool ok = sqlite3_prepare_v2(db, "SELECT COALESCE(max(ticket),0) FROM route_control_audit_v1",
                                -1, &stmt, NULL) == SQLITE_OK &&
              sqlite3_step(stmt) == SQLITE_ROW && sqlite3_column_type(stmt, 0) == SQLITE_INTEGER;
    sqlite3_int64 ticket = ok ? sqlite3_column_int64(stmt, 0) : -1;
    sqlite3_finalize(stmt);
    if (ticket < 0 || ticket >= INT64_MAX) {
        return false;
    }
    *last_ticket = (uint64_t)ticket;
    return true;
}

bool control_audit_append(sqlite3 *db, const struct control_audit *event, bool published)
{
    sqlite3_stmt *stmt = NULL;
    bool ok = sqlite3_prepare_v2(db, "INSERT INTO route_control_audit_v1(ticket,operation,actor,outcome)"
                           "VALUES(?1,?2,?3,?4)", -1, &stmt, NULL) == SQLITE_OK &&
        sqlite3_bind_int64(stmt, 1, (sqlite3_int64)event->ticket) == SQLITE_OK &&
        sqlite3_bind_text(stmt, 2, event->operation, -1, SQLITE_STATIC) == SQLITE_OK &&
        sqlite3_bind_text(stmt, 3, event->administrator ? "administrator" : "local_signal", -1, SQLITE_STATIC) == SQLITE_OK &&
        sqlite3_bind_text(stmt, 4, published ? "published" : "rejected", -1, SQLITE_STATIC) == SQLITE_OK &&
        sqlite3_step(stmt) == SQLITE_DONE;
    sqlite3_finalize(stmt);
    return ok;
}

json_object *control_audit_recent(sqlite3 *db)
{
    sqlite3_stmt *stmt = NULL;
    if (sqlite3_prepare_v2(db, "SELECT seq,ticket,operation,actor,outcome,recorded_at "
                              "FROM route_control_audit_v1 ORDER BY seq DESC LIMIT 32",
                          -1, &stmt, NULL) != SQLITE_OK) {
        return NULL;
    }
    json_object *rows = json_object_new_array();
    int status = SQLITE_NOMEM;
    while (rows && (status = sqlite3_step(stmt)) == SQLITE_ROW) {
        json_object *entry = json_object_new_object();
        if (!entry) {
            status = SQLITE_NOMEM;
            break;
        }
        json_object_object_add(entry, "seq", json_object_new_int64(sqlite3_column_int64(stmt, 0)));
        json_object_object_add(entry, "ticket", json_object_new_int64(sqlite3_column_int64(stmt, 1)));
        /* The legacy outcome is recorded within the worker transaction, before Reactor publication. */
        json_object_object_add(entry, "outcome_scope", json_object_new_string("sqlite_commit"));
        static const char *const fields[] = {"operation", "actor", "outcome", "recorded_at"};
        for (int i = 0; i < 4; i++) {
            const char *value = (const char *)sqlite3_column_text(stmt, i + 2);
            json_object_object_add(entry, fields[i], value ? json_object_new_string(value) : NULL);
        }
        if (json_object_array_add(rows, entry) != 0) {
            json_object_put(entry);
            status = SQLITE_NOMEM;
            break;
        }
    }
    sqlite3_finalize(stmt);
    if (status != SQLITE_DONE) {
        json_object_put(rows);
        return NULL;
    }
    return rows;
}

bool control_stop_read(sqlite3 *db, bool *stopped)
{
    if (sqlite3_exec(db, "CREATE TABLE IF NOT EXISTS route_fault_switch_v1("
                        "id INTEGER PRIMARY KEY CHECK(id=1), stopped INTEGER NOT NULL CHECK(stopped IN(0,1)));"
                        "INSERT OR IGNORE INTO route_fault_switch_v1 VALUES(1,0);", NULL, NULL, NULL) != SQLITE_OK) {
        return false;
    }
    sqlite3_stmt *stmt = NULL;
    int state = -1;
    if (sqlite3_prepare_v2(db, "SELECT stopped FROM route_fault_switch_v1 WHERE id=1", -1, &stmt, NULL) == SQLITE_OK &&
        sqlite3_step(stmt) == SQLITE_ROW) {
        state = sqlite3_column_int(stmt, 0);
    }
    sqlite3_finalize(stmt);
    *stopped = state == 1;
    return state == 0 || state == 1;
}

bool control_stop_commit(sqlite3 *db, const struct control_audit *event)
{
    if (sqlite3_exec(db, "BEGIN IMMEDIATE", NULL, NULL, NULL) != SQLITE_OK) {
        return false;
    }
    if (sqlite3_exec(db, "UPDATE route_fault_switch_v1 SET stopped=1 WHERE id=1", NULL, NULL, NULL) == SQLITE_OK &&
        sqlite3_changes(db) == 1 && control_audit_append(db, event, true) &&
        sqlite3_exec(db, "COMMIT", NULL, NULL, NULL) == SQLITE_OK) {
        return true;
    }
    sqlite3_exec(db, "ROLLBACK", NULL, NULL, NULL);
    return false;
}
