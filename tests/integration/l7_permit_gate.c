#define _POSIX_C_SOURCE 200809L
#include <dlfcn.h>
#include <fcntl.h>
#include <poll.h>
#include <sqlite3.h>
#include <stdatomic.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

/* The test must see the new row from another connection before releasing this worker. */
int sqlite3_step(sqlite3_stmt *statement)
{
    static atomic_bool held;
    int (*next)(sqlite3_stmt *);
    void *symbol = dlsym(RTLD_NEXT, "sqlite3_step");
    _Static_assert(sizeof(next) == sizeof(symbol), "POSIX function pointer size");
    if (!symbol) {
        return SQLITE_ERROR;
    }
    memcpy(&next, &symbol, sizeof(next));
    int result = next(statement);
    const char *gate = getenv("MCPGUARD_TEST_COMMITTED_PERMIT");
    const char *sql = gate && result == SQLITE_DONE ? sqlite3_sql(statement) : NULL;
    if (sql && strstr(sql, "INSERT OR IGNORE INTO operation_ledger_v1")) {
        sqlite3 *db = sqlite3_db_handle(statement);
        if (sqlite3_get_autocommit(db) && sqlite3_changes(db) == 1 && !atomic_exchange(&held, 1)) {
            int fd = open(gate, O_RDWR | O_CLOEXEC | O_NONBLOCK);
            if (fd >= 0) {
                struct pollfd pending = {.fd = fd, .events = POLLIN};
                poll(&pending, 1, 8000);
                close(fd);
            }
        }
    }
    return result;
}
