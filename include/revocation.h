#ifndef MCPGUARD_REVOCATION_H
#define MCPGUARD_REVOCATION_H

#include "route_config.h"

struct sqlite3;
struct control_audit;

struct revocations {
    size_t count;
    char tools[MCP_TOOLS_MAX][MCP_NAME_MAX + 1];
    char generation[65];
};

bool revocation_contains(const struct revocations *set, const char *tool);
bool revocation_open(struct sqlite3 *db, struct revocations *set);
struct revocations *revocation_commit(struct sqlite3 *db, const char *candidate,
                                      const struct control_audit *audit);

#endif
