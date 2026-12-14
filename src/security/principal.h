#ifndef MCPGUARD_PRINCIPAL_STORE_H
#define MCPGUARD_PRINCIPAL_STORE_H

#include "security.h"

struct principal_store;
struct principal_store *principal_store_load(const char *path, const struct route_config *routing);
const struct security_principal *principal_store_match(const struct principal_store *store, const char *authorization);

#endif
