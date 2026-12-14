#include "baseline.h"
#include "route_config.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/types.h>

#define PIN_HISTORY_KEEP "4096"
#define PIN_HISTORY_COLUMNS "tool,port,old_approved,old_pending,approved,pending"
#define PIN_HISTORY_TRIM "DELETE FROM tool_pin_history_v1 WHERE seq <= last_insert_rowid() - " PIN_HISTORY_KEEP ";"

const char *const pin_section_names[PIN_SECTION_COUNT] = {"description", "inputSchema", "outputSchema", "annotations"};

bool baseline_has_history(sqlite3 *db)
{
    sqlite3_stmt *stmt = NULL;
    bool enabled = sqlite3_prepare_v2(db, "SELECT 1 FROM sqlite_master WHERE type='table' "
                                      "AND name='tool_pin_history_v1'", -1, &stmt, NULL) == SQLITE_OK &&
                   sqlite3_step(stmt) == SQLITE_ROW;
    sqlite3_finalize(stmt);
    return enabled;
}

static bool enable_history(sqlite3 *db)
{
    static const char schema[] =
        "BEGIN IMMEDIATE;"
        "CREATE TABLE IF NOT EXISTS tool_pin_history_v1("
        "seq INTEGER PRIMARY KEY, tool TEXT NOT NULL, port INTEGER NOT NULL,"
        "old_approved TEXT, old_pending TEXT, approved TEXT, pending TEXT,"
        "recorded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);"
        "CREATE TABLE IF NOT EXISTS tool_pin_sections_v1("
        "seq INTEGER PRIMARY KEY, digest TEXT NOT NULL UNIQUE, sections BLOB NOT NULL);"
        "CREATE INDEX IF NOT EXISTS tool_pin_history_lookup_v1 ON tool_pin_history_v1(tool,port,seq);"
        "CREATE TRIGGER IF NOT EXISTS tool_pin_history_insert_v1 AFTER INSERT ON tool_pins_v1 BEGIN "
        "INSERT INTO tool_pin_history_v1(" PIN_HISTORY_COLUMNS ") "
        "VALUES(new.tool,new.port,NULL,NULL,new.approved,new.pending);"
        PIN_HISTORY_TRIM
        "END;"
        "CREATE TRIGGER IF NOT EXISTS tool_pin_history_update_v1 AFTER UPDATE OF approved,pending ON tool_pins_v1 "
        "WHEN old.approved IS NOT new.approved OR old.pending IS NOT new.pending BEGIN "
        "INSERT INTO tool_pin_history_v1(" PIN_HISTORY_COLUMNS ") "
        "VALUES(new.tool,new.port,old.approved,old.pending,new.approved,new.pending);"
        PIN_HISTORY_TRIM
        "END;COMMIT;";
    if (sqlite3_exec(db, schema, NULL, NULL, NULL) == SQLITE_OK) {
        return true;
    }
    sqlite3_exec(db, "ROLLBACK", NULL, NULL, NULL);
    return false;
}

sqlite3 *baseline_open(const char *filename)
{
    if (!filename || !*filename || strcmp(filename, ":memory:") == 0) {
        return NULL;
    }
    sqlite3 *db = NULL;
    mode_t mask = umask(0077);
    int result = sqlite3_open_v2(filename, &db, SQLITE_OPEN_READWRITE | SQLITE_OPEN_CREATE, NULL);
    umask(mask);
    if (result != SQLITE_OK || sqlite3_exec(db,
        "CREATE TABLE IF NOT EXISTS tool_pins_v1("
        "tool TEXT NOT NULL, port INTEGER NOT NULL, approved TEXT, pending TEXT,"
        "PRIMARY KEY(tool,port))", NULL, NULL, NULL) != SQLITE_OK) {
        sqlite3_close(db);
        return NULL;
    }
    const char *history = getenv("MCPGUARD_PIN_HISTORY");
    if ((history && strcmp(history, "on")) ||
        ((history || baseline_has_history(db)) && !enable_history(db))) {
        sqlite3_close(db);
        return NULL;
    }
    return db;
}

static sqlite3_stmt *statement(sqlite3 *db, const char *sql, const char *tool, unsigned port)
{
    sqlite3_stmt *stmt = NULL;
    if (sqlite3_prepare_v2(db, sql, -1, &stmt, NULL) != SQLITE_OK ||
        sqlite3_bind_text(stmt, 1, tool, -1, SQLITE_STATIC) != SQLITE_OK ||
        sqlite3_bind_int(stmt, 2, (int)port) != SQLITE_OK) {
        sqlite3_finalize(stmt);
        return NULL;
    }
    return stmt;
}

static const char unavailable[] = "baseline_unavailable";

static const char *observe_digest(sqlite3 *db, const char *tool, unsigned port,
                                  const char *digest, bool enroll, bool *written)
{
    const char *observed = digest ? digest : "removed";
    const char *approved = digest && enroll ? digest : NULL;
    const char *pending = approved ? NULL : observed;
    sqlite3_stmt *stmt = statement(db,
        "INSERT INTO tool_pins_v1(tool,port,approved,pending) VALUES(?1,?2,?3,?4) "
        "ON CONFLICT(tool,port) DO UPDATE SET pending="
        "CASE WHEN approved IS ?5 AND pending IS NULL THEN NULL ELSE ?5 END "
        "WHERE pending IS NOT ?5 AND (approved IS NOT ?5 OR pending IS NOT NULL) "
        "RETURNING pending", tool, port);
    if (!stmt || sqlite3_bind_text(stmt, 3, approved, -1, SQLITE_STATIC) != SQLITE_OK ||
        sqlite3_bind_text(stmt, 4, pending, -1, SQLITE_STATIC) != SQLITE_OK ||
        sqlite3_bind_text(stmt, 5, observed, -1, SQLITE_STATIC) != SQLITE_OK) {
        sqlite3_finalize(stmt);
        return unavailable;
    }
    int result = sqlite3_step(stmt);
    if (result == SQLITE_ROW) {
        bool quarantined = sqlite3_column_type(stmt, 0) != SQLITE_NULL;
        result = sqlite3_step(stmt);
        sqlite3_finalize(stmt);
        if (result != SQLITE_DONE) {
            return unavailable;
        }
        *written = true;
        return quarantined ? "definition_quarantined" : NULL;
    }
    sqlite3_finalize(stmt);
    if (result != SQLITE_DONE) {
        return unavailable;
    }

    stmt = statement(db, "SELECT approved,pending FROM tool_pins_v1 WHERE tool=?1 AND port=?2",
                     tool, port);
    if (!stmt || sqlite3_step(stmt) != SQLITE_ROW) {
        sqlite3_finalize(stmt);
        return unavailable;
    }
    const unsigned char *current = sqlite3_column_text(stmt, 0);
    bool match = current && strcmp((const char *)current, observed) == 0 &&
                 sqlite3_column_type(stmt, 1) == SQLITE_NULL;
    sqlite3_finalize(stmt);
    return match ? NULL : "definition_quarantined";
}

static bool store_sections(sqlite3 *db, const struct security_pin *pin)
{
    sqlite3_stmt *stmt = NULL;
    bool ok = sqlite3_prepare_v2(db, "INSERT OR IGNORE INTO tool_pin_sections_v1(digest,sections) VALUES(?1,?2)",
                                 -1, &stmt, NULL) == SQLITE_OK &&
        sqlite3_bind_text(stmt, 1, pin->digest, -1, SQLITE_STATIC) == SQLITE_OK &&
        sqlite3_bind_blob(stmt, 2, &pin->sections, (int)sizeof(pin->sections), SQLITE_STATIC) == SQLITE_OK &&
        sqlite3_step(stmt) == SQLITE_DONE;
    bool added = ok && sqlite3_changes(db) == 1;
    sqlite3_finalize(stmt);
    return ok && (!added || sqlite3_exec(db, "DELETE FROM tool_pin_sections_v1 "
                                          "WHERE seq <= last_insert_rowid() - " PIN_HISTORY_KEEP,
                                          NULL, NULL, NULL) == SQLITE_OK);
}

static bool unchanged_pin(sqlite3 *db, const struct security_pin *pin, const char **reason)
{
    sqlite3_stmt *stmt = statement(db, "SELECT approved IS ?3 AND pending IS NULL FROM tool_pins_v1 "
        "WHERE tool=?1 AND port=?2 AND (pending IS ?3 OR (approved IS ?3 AND pending IS NULL)) "
        "AND EXISTS(SELECT 1 FROM tool_pin_sections_v1 WHERE digest=?3)", pin->key, pin->port);
    bool found = stmt && sqlite3_bind_text(stmt, 3, pin->digest, -1, SQLITE_STATIC) == SQLITE_OK &&
                 sqlite3_step(stmt) == SQLITE_ROW;
    if (found) {
        *reason = sqlite3_column_int(stmt, 0) ? NULL : "definition_quarantined";
    }
    sqlite3_finalize(stmt);
    return found;
}

const char *baseline_observe_pin(sqlite3 *db, const struct security_pin *pin)
{
    bool record = pin->record_sections && pin->digest[0];
    if (record && sqlite3_exec(db, "BEGIN IMMEDIATE", NULL, NULL, NULL) != SQLITE_OK) {
        return unavailable;
    }
    bool written = false;
    const char *digest = pin->digest[0] ? pin->digest : NULL;
    const char *reason = NULL;
    bool unchanged = record && unchanged_pin(db, pin, &reason);
    if (!unchanged) {
        reason = observe_digest(db, pin->key, pin->port, digest, pin->enroll, &written);
    }
    if (record && (reason == unavailable || (!unchanged && !store_sections(db, pin)) ||
        sqlite3_exec(db, "COMMIT", NULL, NULL, NULL) != SQLITE_OK)) {
        sqlite3_exec(db, "ROLLBACK", NULL, NULL, NULL);
        return unavailable;
    }
    if (written) {
        fprintf(stderr, "security=%s tool=%s port=%u reason=%s fingerprint=%s\n",
                reason ? "QUARANTINE" : "AUDIT", pin->key, pin->port,
                reason ? (digest ? "definition_changed" : "tool_removed") : "baseline_created",
                digest ? digest : "removed");
    }
    return reason;
}
static bool apply_approval(sqlite3 *db, const char *tool, unsigned port, const char *digest)
{
    if (strlen(digest) != 64 || strspn(digest, "0123456789abcdef") != 64) {
        return false;
    }
    sqlite3_stmt *stmt = statement(db, "UPDATE tool_pins_v1 SET approved=pending,pending=NULL "
                                       "WHERE tool=?1 AND port=?2 AND pending=?3", tool, port);
    bool ok = stmt && sqlite3_bind_text(stmt, 3, digest, -1, SQLITE_STATIC) == SQLITE_OK &&
              sqlite3_step(stmt) == SQLITE_DONE && sqlite3_changes(db) == 1;
    sqlite3_finalize(stmt);
    return ok;
}

bool baseline_approve_registered(sqlite3 *db, const char *tool, const char *digest)
{
    if (!route_registry_tool_name(tool)) {
        return false;
    }
    char key[sizeof("@registry/") + MCP_NAME_MAX];
    snprintf(key, sizeof(key), "@registry/%s", tool);
    return apply_approval(db, key, 0, digest);
}

static bool approve(const char *database, const char *tool, unsigned port, const char *digest)
{
    if (strlen(digest) != 64 || strspn(digest, "0123456789abcdef") != 64) {
        return false;
    }
    sqlite3 *db = baseline_open(database);
    if (!db) {
        return false;
    }
    bool ok = apply_approval(db, tool, port, digest);
    sqlite3_close(db);
    if (ok) {
        fprintf(stderr, "security=AUDIT tool=%s port=%u reason=baseline_approved fingerprint=%s\n",
                tool, port, digest);
    }
    return ok;
}
bool security_approve(const char *database, const char *tool, unsigned port, const char *digest)
{
    return (!strcmp(tool, "documents__search") || !strcmp(tool, "operations__add")) &&
           approve(database, tool, port, digest);
}

bool security_approve_route(const char *database, const char *tool, const char *digest)
{
    if (!route_registry_tool_name(tool)) {
        return false;
    }
    char key[sizeof("@registry/") + MCP_NAME_MAX];
    snprintf(key, sizeof(key), "@registry/%s", tool);
    return approve(database, key, 0, digest);
}

static bool load_sections(sqlite3_stmt *lookup, const char *digest, struct pin_sections *sections)
{
    if (!lookup || !digest) {
        return false;
    }
    bool ok = sqlite3_bind_text(lookup, 1, digest, -1, SQLITE_TRANSIENT) == SQLITE_OK &&
              sqlite3_step(lookup) == SQLITE_ROW &&
              sqlite3_column_type(lookup, 0) == SQLITE_BLOB &&
              sqlite3_column_bytes(lookup, 0) == (int)sizeof(*sections);
    if (ok) {
        memcpy(sections, sqlite3_column_blob(lookup, 0), sizeof(*sections));
    }
    sqlite3_reset(lookup);
    return ok;
}

static void compare_sections(json_object *row, sqlite3_stmt *lookup, const char *old, const char *next)
{
    struct pin_sections before, after;
    if (!load_sections(lookup, old, &before) || !load_sections(lookup, next, &after)) {
        json_object_object_add(row, "changed_sections", NULL);
        return;
    }
    json_object *diff = json_object_new_array();
    for (size_t i = 0; diff && i < PIN_SECTION_COUNT; i++) {
        if (memcmp(before.digests[i], after.digests[i], TOOL_DIGEST_SIZE)) {
            json_object_array_add(diff, json_object_new_string(pin_section_names[i]));
        }
    }
    json_object_object_add(row, "changed_sections", diff);
}
json_object *security_pin_history(const char *database, const char *tool, unsigned port)
{
    char key[sizeof("@registry/") + MCP_NAME_MAX];
    if (port) {
        if (strcmp(tool, "documents__search") && strcmp(tool, "operations__add")) {
            return NULL;
        }
    } else {
        if (!route_registry_tool_name(tool)) {
            return NULL;
        }
        snprintf(key, sizeof(key), "@registry/%s", tool);
        tool = key;
    }
    sqlite3 *db = NULL;
    if (sqlite3_open_v2(database, &db, SQLITE_OPEN_READONLY, NULL) != SQLITE_OK) {
        sqlite3_close(db);
        return NULL;
    }
    sqlite3_stmt *stmt = statement(db,
        "SELECT seq,recorded_at,old_approved,old_pending,approved,pending FROM tool_pin_history_v1 "
        "WHERE tool=?1 AND port=?2 ORDER BY seq DESC LIMIT 64", tool, port);
    sqlite3_stmt *lookup = NULL;
    sqlite3_prepare_v2(db, "SELECT sections FROM tool_pin_sections_v1 WHERE digest=?1", -1, &lookup, NULL);
    json_object *history = stmt ? json_object_new_array() : NULL;
    if (history) {
        int status;
        while ((status = sqlite3_step(stmt)) == SQLITE_ROW) {
            json_object *row = json_object_new_object();
            if (!row) {
                status = SQLITE_NOMEM;
                break;
            }
            json_object_object_add(row, "seq", json_object_new_int64(sqlite3_column_int64(stmt, 0)));
            static const char *const fields[] = {"recorded_at", "old_approved", "old_pending", "approved", "pending"};
            for (int i = 0; i < 5; i++) {
                const char *text = (const char *)sqlite3_column_text(stmt, i + 1);
                json_object_object_add(row, fields[i], text ? json_object_new_string(text) : NULL);
            }
            const char *old = (const char *)sqlite3_column_text(stmt, 3);
            const char *next = (const char *)sqlite3_column_text(stmt, 5);
            compare_sections(row, lookup, old ? old : (const char *)sqlite3_column_text(stmt, 2),
                             next ? next : (const char *)sqlite3_column_text(stmt, 4));
            if (json_object_array_add(history, row) != 0) {
                json_object_put(row);
                status = SQLITE_NOMEM;
                break;
            }
        }
        if (status != SQLITE_DONE) {
            json_object_put(history);
            history = NULL;
        }
    }
    sqlite3_finalize(lookup);
    sqlite3_finalize(stmt);
    sqlite3_close(db);
    return history;
}

json_object *baseline_registered_pins(const char *filename, const struct route_config *routing)
{
    sqlite3 *db = NULL;
    if (sqlite3_open_v2(filename, &db, SQLITE_OPEN_READONLY, NULL) != SQLITE_OK) {
        sqlite3_close(db);
        return NULL;
    }
    sqlite3_stmt *stmt = NULL;
    json_object *rows = json_object_new_array();
    sqlite3_stmt *lookup = NULL;
    sqlite3_prepare_v2(db, "SELECT sections FROM tool_pin_sections_v1 WHERE digest=?1", -1, &lookup, NULL);
    bool ok = rows && sqlite3_prepare_v2(db, "SELECT approved,pending FROM tool_pins_v1 WHERE tool=?1 AND port=0",
                                         -1, &stmt, NULL) == SQLITE_OK;
    for (size_t i = 0; ok && i < MCP_UPSTREAMS_MAX; i++) {
        const struct route_binding *binding = &routing->bindings[i];
        for (size_t j = 0; ok && j < binding->tool_count; j++) {
            const char *tool = binding->tools[j].public_name;
            char key[sizeof("@registry/") + MCP_NAME_MAX];
            snprintf(key, sizeof(key), "@registry/%s", tool);
            if (sqlite3_bind_text(stmt, 1, key, -1, SQLITE_TRANSIENT) != SQLITE_OK) {
                ok = false;
                break;
            }
            int status = sqlite3_step(stmt);
            if (status == SQLITE_ROW) {
                json_object *item = json_object_new_object();
                if (!item) {
                    ok = false;
                    break;
                }
                json_object_object_add(item, "tool", json_object_new_string(tool));
                const char *approved = (const char *)sqlite3_column_text(stmt, 0);
                const char *pending = (const char *)sqlite3_column_text(stmt, 1);
                json_object_object_add(item, "approved", approved ? json_object_new_string(approved) : NULL);
                json_object_object_add(item, "pending", pending ? json_object_new_string(pending) : NULL);
                if (approved && pending) {
                    compare_sections(item, lookup, approved, pending);
                }
                if (json_object_array_add(rows, item) != 0) {
                    json_object_put(item);
                    ok = false;
                }
            } else if (status != SQLITE_DONE) {
                ok = false;
            }
            sqlite3_reset(stmt);
        }
    }
    sqlite3_finalize(lookup);
    sqlite3_finalize(stmt);
    sqlite3_close(db);
    if (!ok) {
        json_object_put(rows);
        return NULL;
    }
    return rows;
}
