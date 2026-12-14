#define _POSIX_C_SOURCE 200809L
#include <dlfcn.h>
#include <fcntl.h>
#include <poll.h>
#include <sqlite3.h>
#include <stdatomic.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

/* Hold only a successful COMMIT on this fixture's control database. */
int sqlite3_exec(sqlite3 *db, const char *sql, int (*callback)(void *, int, char **, char **),
                 void *argument, char **error)
{
    static atomic_bool held;
    void *symbol = dlsym(RTLD_NEXT, "sqlite3_exec");
    int (*next)(sqlite3 *, const char *, sqlite3_callback, void *, char **);
    _Static_assert(sizeof(next) == sizeof(symbol), "POSIX function pointer size");
    if (!symbol) {
        return SQLITE_ERROR;
    }
    memcpy(&next, &symbol, sizeof(next));
    int result = next(db, sql, callback, argument, error);
    const char *gate = getenv("MCPGUARD_TEST_AFTER_COMMIT_FIFO");
    const char *expected = getenv("MCPGUARD_ROUTE_STATE");
    if (gate && expected && result == SQLITE_OK && sql && !strcmp(sql, "COMMIT")) {
        const char *file = sqlite3_db_filename(db, "main");
        if (file && !strcmp(expected, file) && !atomic_exchange(&held, 1)) {
            int fd = open(gate, O_RDWR | O_CLOEXEC | O_NONBLOCK);
            if (fd >= 0) {
                struct pollfd wait = {.fd = fd, .events = POLLIN};
                poll(&wait, 1, 8000);
                close(fd);
            }
        }
    }
    return result;
}
