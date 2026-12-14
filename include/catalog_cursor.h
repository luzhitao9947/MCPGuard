#ifndef MCPGUARD_CATALOG_CURSOR_H
#define MCPGUARD_CATALOG_CURSOR_H

#include <json-c/json.h>
#include <stdint.h>

struct catalog_cursors;
struct security_principal;

struct catalog_cursors *catalog_cursors_open(unsigned page_size);
void catalog_cursors_close(struct catalog_cursors *store);
void catalog_cursors_clear(struct catalog_cursors *store);
json_object *catalog_first_page(struct catalog_cursors *store, json_object *envelope, json_object *id,
                                const struct security_principal *principal, uint64_t now);
json_object *catalog_next_page(struct catalog_cursors *store, json_object *params, json_object *id,
                               const struct security_principal *principal, uint64_t now);

#endif
