#define _POSIX_C_SOURCE 200809L
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <sqlite3.h>
#include <stdatomic.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

/* Test-only interposer. Hold the first selected write at sqlite3_step. */
int sqlite3_step(sqlite3_stmt *statement)
{
    static atomic_bool gated;
    int (*next)(sqlite3_stmt *);
    void *symbol = dlsym(RTLD_NEXT, "sqlite3_step");
    _Static_assert(sizeof(next) == sizeof(symbol), "POSIX function pointer size");
    if (!symbol) {
        return SQLITE_ERROR;
    }
    memcpy(&next, &symbol, sizeof(next));
    const char *path = getenv("MCPGUARD_TEST_SQLITE_GATE");
    const char *target = getenv("MCPGUARD_TEST_LEDGER_GATE") ?
        "INSERT OR IGNORE INTO operation_ledger_v1" : "INSERT INTO tool_pins_v1";
    const char *sql = path ? sqlite3_sql(statement) : NULL;
    if (sql && strstr(sql, target) &&
        !atomic_exchange(&gated, 1)) {
        int fd = open(path, O_RDONLY | O_CLOEXEC);
        if (fd < 0) {
            return SQLITE_IOERR;
        }
        char release;
        while (read(fd, &release, 1) < 0 && errno == EINTR) {
        }
        close(fd);
    }
    return next(statement);
}
