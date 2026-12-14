#ifndef MCPGUARD_SECURITY_H
#define MCPGUARD_SECURITY_H

#include "protocol.h"

#define TOOL_DIGEST_SIZE 65U
#define SECURITY_PRINCIPAL_TOOLS 32U

enum security_mode { SECURITY_OFF, SECURITY_PATTERN, SECURITY_FULL };
enum security_scope { SECURITY_CATALOG, SECURITY_ARGUMENTS, SECURITY_OUTPUT };

struct security;
struct route_config;
struct route_document;
struct operation_entry;
struct security_policy;
struct principal_store;
struct security_principal {
    char id[49], tenant[49], generation[33];
    uint64_t credential_generation;
    unsigned char actor[32];
    bool mrtr, subscriptions;
    unsigned max_outstanding, tenant_max_outstanding;
    size_t tool_count;
    char tools[SECURITY_PRINCIPAL_TOOLS][MCP_NAME_MAX + 1];
};

struct security *security_load(const struct route_config *routing, const struct route_document *document);
struct security_policy *security_startup_policy(const struct security *security);
struct security_policy *security_reload_policy(const struct security *security, const struct route_config *routing,
                                               const struct route_document *document);
void security_policy_free(struct security_policy *policy);
void security_free(struct security *security);
enum security_mode security_mode(const struct security *security);
bool security_token_valid(const char *token);
bool security_token_matches(const char *token, const char *header);
bool security_requires_token(const struct security *security);
bool security_authorized(const struct security *security, const char *header);
bool security_modern_authorized(const struct security *security, const char *header);
bool security_authenticate(const struct security *security, const struct principal_store *snapshot,
                           const char *header, bool legacy,
                           const struct security_principal **principal);
struct principal_store *security_snapshot_principals(const struct route_config *routing,
                                                      const struct route_document *document);
bool security_principal_preserved(const struct principal_store *store, const struct security_principal *before);
bool security_subscription_preserved(const struct principal_store *store, const unsigned char actor[32]);
bool security_operations_enabled(const struct security *security);
bool security_has_principals(const struct security *security);
const char *security_record_operation(const struct security *security, const struct operation_entry *entry);
bool security_principal_allows(const struct security_principal *principal, const char *tool);
const char *security_inspect(struct security_policy *policy, enum security_scope scope,
                             const char *tool, json_object *value);
bool security_policy_matches_routes(const struct security *security, const struct route_config *routing);
struct sink_rule {
    char tool[MCP_NAME_MAX + 1];
    char operation[25];
    char destination[65];
    char data_scope[65];
    size_t max_bytes;
};

const struct sink_rule *security_sink_rule(const struct security_policy *policy, const char *tool);
bool security_sink_authorized(const struct sink_rule *rule, json_object *arguments);
bool security_buffer_result(const struct security_policy *policy, const char *tool);
bool security_first_enroll(const struct security *security);
bool security_rate(struct security *security, const char *tool);
#define PIN_SECTION_COUNT 4
struct pin_sections {
    char digests[PIN_SECTION_COUNT][TOOL_DIGEST_SIZE];
};

struct security_pin {
    char key[sizeof("@registry/") + MCP_NAME_MAX];
    char digest[TOOL_DIGEST_SIZE];
    struct pin_sections sections;
    bool record_sections;
    unsigned port;
    bool enroll;
};

bool security_pin_prepare(struct security_pin *pin, const struct security *security,
                          const struct route_config *routing, size_t index,
                          const char *name, json_object *definition, bool enroll);
const char *security_pin_check(struct security *security, const struct security_pin *pin);
bool security_approve(const char *database, const char *tool, unsigned port, const char *digest);
bool security_approve_route(const char *database, const char *tool, const char *digest);
json_object *security_pin_history(const char *database, const char *tool, unsigned port);
bool tool_digest(json_object *definition, char output[TOOL_DIGEST_SIZE]);
bool tool_route_digest(json_object *definition, const char *binding, char output[TOOL_DIGEST_SIZE]);
json_object *security_error(json_object *id, const char *reason);
bool security_schema_supported(json_object *schema);
bool security_parameter_schema_supported(json_object *schema);
bool security_schema_matches(json_object *schema, json_object *value);
bool security_output_valid(json_object *message, json_object *definition);
void security_mark_untrusted(json_object *value, const char *source);

#endif
