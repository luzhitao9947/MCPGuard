#define _POSIX_C_SOURCE 200809L
#include "groups.h"
#include "trace.h"

#include <assert.h>
#include <stdio.h>
#include <stdlib.h>
#include <unistd.h>

int main(void)
{
    char path[] = "/tmp/mcpguard-r2-XXXXXX";
    int fd = mkstemp(path);
    assert(fd >= 0);
    close(fd);
    struct trace_spool *db = trace_spool_open(path, 64, 60, 256, 64);
    assert(db);
    struct spool_groups groups = {0};
    for (unsigned i = 1; i <= 65; i++) {
        struct spool_ingest item = spool_group_record(&groups, db, i, 1, 1, false, true, json_object_new_object());
        assert(!item.spans);
    }
    assert(groups.active == 64 && groups.spans == 64);
    assert(trace_spool_health(db).critical_losses[SPOOL_LOSS_STAGING] == 1);
    spool_groups_prune(&groups, db, UINT64_C(31000000000), false);
    assert(groups.active == 0 && !groups.spans && !groups.bytes);
    assert(trace_spool_health(db).critical_losses[SPOOL_LOSS_STAGING_TTL] == 64);
    spool_group_record(&groups, db, 66, 1, 1, false, true, json_object_new_object());
    spool_group_record(&groups, db, 66, 2, 3, true, false, json_object_new_object());
    struct spool_health h = trace_spool_health(db);
    assert(h.loss_spans[SPOOL_LOSS_INCOMPLETE] == 2 && h.critical_losses[SPOOL_LOSS_INCOMPLETE] == 1);
    trace_spool_close(db);
    assert(unlink(path) == 0);
    puts("65 critical spans: 1 staging rejection, 64 expiries; gap discarded 1/2 critical");
    return 0;
}
