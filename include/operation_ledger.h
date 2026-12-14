#ifndef MCPGUARD_OPERATION_LEDGER_H
#define MCPGUARD_OPERATION_LEDGER_H

#include <stdbool.h>
#include <sqlite3.h>

enum operation_state {
    OPERATION_PERMITTED = 1, OPERATION_UNKNOWN, OPERATION_CONFIRMED_SUCCESS,
    OPERATION_CONFIRMED_FAILURE, OPERATION_CANCELLED_BEFORE_DISPATCH
};

struct operation_entry {
    char key[65];
    char scope[65];
    enum operation_state state;
};

int operation_ledger_open(sqlite3 *db);
const char *operation_ledger_record(sqlite3 *db, const struct operation_entry *entry);

#endif
