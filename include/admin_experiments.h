#ifndef MCPGUARD_ADMIN_EXPERIMENTS_H
#define MCPGUARD_ADMIN_EXPERIMENTS_H

#include <stdbool.h>
#include <stdint.h>
#include <json-c/json.h>

enum { EXPERIMENT_JOB_MAX = 8, EXPERIMENT_HISTORY_MAX = 24 };

struct admin_experiments;
struct control_audit;
struct sqlite3;

struct admin_experiments *admin_experiments_open(const char *directory);
void admin_experiments_close(struct admin_experiments *runner);
json_object *admin_experiments_catalog(const struct admin_experiments *runner);
bool admin_experiments_parameters(const struct admin_experiments *runner, json_object *body,
                                  unsigned *experiment, unsigned *count);
bool admin_experiments_run(struct admin_experiments *runner, unsigned experiment, unsigned count,
                           struct sqlite3 *db, const struct control_audit *audit);
bool admin_experiments_cancel(struct admin_experiments *runner, uint64_t id,
                              struct sqlite3 *db, const struct control_audit *audit);
json_object *admin_experiments_poll(struct admin_experiments *runner, struct sqlite3 *db, unsigned *slot);
json_object *admin_experiments_jobs(const struct admin_experiments *runner, bool *active);
bool admin_experiments_restore(const struct admin_experiments *runner, struct sqlite3 *db, uint64_t *last_ticket,
                               json_object **history, json_object **history_results);

#endif
