#ifndef MCPGUARD_BASELINE_H
#define MCPGUARD_BASELINE_H

#include "security.h"
#include <sqlite3.h>

sqlite3 *baseline_open(const char *filename);
extern const char *const pin_section_names[PIN_SECTION_COUNT];
json_object *baseline_registered_pins(const char *filename, const struct route_config *routing);
bool baseline_approve_registered(sqlite3 *db, const char *tool, const char *digest);
bool baseline_has_history(sqlite3 *db);
const char *baseline_observe_pin(sqlite3 *db, const struct security_pin *pin);

#endif
