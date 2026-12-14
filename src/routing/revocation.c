#include "revocation.h"
#include "control_audit.h"

#include <openssl/evp.h>
#include <sqlite3.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

bool revocation_contains(const struct revocations *set, const char *tool)
{
    for (size_t i = 0; i < set->count; i++) {
        if (!strcmp(set->tools[i], tool)) {
            return true;
        }
    }
    return false;
}

static int compare_names(const void *a, const void *b)
{
    return strcmp(a, b);
}

static bool set_generation(struct revocations *set)
{
    qsort(set->tools, set->count, sizeof(set->tools[0]), compare_names);
    EVP_MD_CTX *ctx = EVP_MD_CTX_new();
    bool ok = ctx && EVP_DigestInit_ex(ctx, EVP_sha256(), NULL) == 1;
    for (size_t i = 0; ok && i < set->count; i++) {
        ok = EVP_DigestUpdate(ctx, set->tools[i], strlen(set->tools[i]) + 1) == 1;
    }
    unsigned char digest[32];
    ok = ok && EVP_DigestFinal_ex(ctx, digest, NULL) == 1;
    EVP_MD_CTX_free(ctx);
    for (size_t i = 0; ok && i < sizeof(digest); i++) {
        snprintf(set->generation + i * 2, 3, "%02x", (unsigned int)digest[i]);
    }
    return ok;
}

static bool load(sqlite3 *db, struct revocations *set)
{
    sqlite3_stmt *stmt = NULL;
    bool ok = sqlite3_prepare_v2(db, "SELECT tool FROM route_revocations_v1", -1, &stmt, NULL) == SQLITE_OK;
    while (ok) {
        int status = sqlite3_step(stmt);
        if (status == SQLITE_DONE) {
            break;
        }
        if (status != SQLITE_ROW || sqlite3_column_type(stmt, 0) != SQLITE_TEXT ||
            set->count == MCP_TOOLS_MAX) {
            ok = false;
            break;
        }
        const char *tool = (const char *)sqlite3_column_text(stmt, 0);
        if (!route_registry_tool_name(tool) || strlen(tool) != (size_t)sqlite3_column_bytes(stmt, 0)) {
            ok = false;
            break;
        }
        memcpy(set->tools[set->count++], tool, strlen(tool) + 1);
    }
    sqlite3_finalize(stmt);
    return ok;
}

bool revocation_open(sqlite3 *db, struct revocations *set)
{
    return sqlite3_exec(db, "CREATE TABLE IF NOT EXISTS route_revocations_v1("
                        "tool TEXT NOT NULL PRIMARY KEY)", NULL, NULL, NULL) == SQLITE_OK &&
           load(db, set) && set_generation(set);
}

static bool insert(sqlite3 *db, struct revocations *set, json_object *list)
{
    sqlite3_stmt *stmt = NULL;
    bool ok = sqlite3_prepare_v2(db, "INSERT INTO route_revocations_v1(tool) VALUES(?1)",
                                 -1, &stmt, NULL) == SQLITE_OK;
    for (size_t i = 0; ok && i < json_object_array_length(list); i++) {
        json_object *item = json_object_array_get_idx(list, i);
        const char *tool = json_object_is_type(item, json_type_string) ? json_object_get_string(item) : NULL;
        if (!route_registry_tool_name(tool) || strlen(tool) != (size_t)json_object_get_string_len(item)) {
            ok = false;
        } else if (!revocation_contains(set, tool)) {
            ok = set->count < MCP_TOOLS_MAX &&
                 sqlite3_bind_text(stmt, 1, tool, -1, SQLITE_STATIC) == SQLITE_OK &&
                 sqlite3_step(stmt) == SQLITE_DONE && sqlite3_reset(stmt) == SQLITE_OK;
            if (ok) {
                memcpy(set->tools[set->count++], tool, strlen(tool) + 1);
            }
        }
    }
    sqlite3_finalize(stmt);
    return ok;
}

struct revocations *revocation_commit(sqlite3 *db, const char *candidate,
                                      const struct control_audit *audit)
{
    struct route_document document;
    json_object *list = route_document_read(&document, candidate) ?
        mcp_parse(document.bytes, document.length) : NULL;
    struct revocations *set = NULL;
    if (json_object_is_type(list, json_type_array) && json_object_array_length(list) > 0 &&
        json_object_array_length(list) <= MCP_TOOLS_MAX) {
        set = calloc(1, sizeof(*set));
        if (set && sqlite3_exec(db, "BEGIN IMMEDIATE", NULL, NULL, NULL) == SQLITE_OK) {
            if (load(db, set) && insert(db, set, list) && set_generation(set) && control_audit_append(db, audit, true) &&
                sqlite3_exec(db, "COMMIT", NULL, NULL, NULL) == SQLITE_OK) {
                json_object_put(list);
                return set;
            }
            sqlite3_exec(db, "ROLLBACK", NULL, NULL, NULL);
        }
    }
    free(set);
    json_object_put(list);
    return NULL;
}
