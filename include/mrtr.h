#ifndef MCPGUARD_MRTR_H
#define MCPGUARD_MRTR_H

#include "protocol.h"
#include <stdbool.h>
#include <stdint.h>
#include <json-c/json.h>

enum { MCP_MRTR_PRINCIPAL_BYTES = 32, MCP_MRTR_HANDLE_BYTES = 33, MCP_MRTR_RULES = 8, MCP_MRTR_TICKETS = 16 };
struct mrtr_store;
struct mrtr_ticket;
struct mrtr_rule {
    char name[MCP_NAME_MAX + 1];
    char url[1025];
    unsigned ttl_ms, operation_ms, rounds, pending, per_client;
    bool forms;
};
struct mrtr_config {
    struct mrtr_rule rules[MCP_MRTR_RULES];
    unsigned count, pending;
};

bool mrtr_config_read(struct mrtr_config *config, const char *path);
const struct mrtr_rule *mrtr_rule_find(const struct mrtr_config *config, const char *name);
struct mrtr_store *mrtr_open(unsigned pending);
void mrtr_clear(struct mrtr_store *store);
void mrtr_close(struct mrtr_store *store);
bool mrtr_principal(const char *authorization, unsigned char output[MCP_MRTR_PRINCIPAL_BYTES]);
bool mrtr_url_valid(const char *url);
bool mrtr_input_required(json_object *response, json_object *id, bool forms, const char *approved_url);
struct mrtr_ticket *mrtr_reserve(struct mrtr_store *store, const struct mrtr_rule *rule, uint64_t now,
                                 const unsigned char principal[MCP_MRTR_PRINCIPAL_BYTES]);
void mrtr_release(struct mrtr_ticket *ticket);
json_object *mrtr_issue(struct mrtr_store *store, struct mrtr_ticket *ticket, uint64_t now, json_object *arguments,
                        json_object *id, json_object *state, json_object *inputs, unsigned round, uint64_t deadline);
bool mrtr_consume(struct mrtr_store *store, const struct mrtr_rule *rule, uint64_t now,
                          const unsigned char principal[MCP_MRTR_PRINCIPAL_BYTES],
                          const char *handle, json_object *arguments, json_object *id, json_object *answers,
                          bool forms, bool urls, json_object **state, unsigned *round, uint64_t *expires, uint64_t *deadline);

#endif
