#ifndef MCPGUARD_CONTROL_AUDIT_H
#define MCPGUARD_CONTROL_AUDIT_H

#include <stdbool.h>
#include <stdint.h>

struct sqlite3;
struct json_object;

struct control_audit {
    uint64_t ticket;
    const char *operation;
    bool administrator;
};

struct json_object *control_audit_recent(struct sqlite3 *db);
bool control_stop_read(struct sqlite3 *db, bool *stopped);
bool control_stop_commit(struct sqlite3 *db, const struct control_audit *event);
bool control_audit_open(struct sqlite3 *db);
bool control_audit_last_ticket(struct sqlite3 *db, uint64_t *last_ticket);
bool control_audit_append(struct sqlite3 *db, const struct control_audit *event, bool published);

#endif
