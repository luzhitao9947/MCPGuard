#ifndef MCPGUARD_ROUTE_CONFIG_H
#define MCPGUARD_ROUTE_CONFIG_H

#include "protocol.h"

#define MCP_ROUTE_CONFIG_BYTES 16384
#define MCP_UPSTREAMS_MAX 8
#define MCP_SERVER_ID_MAX 32
#define MCP_UPSTREAM_IP_MAX 45
#define MCP_UPSTREAM_TLS_NAME_MAX 253
#define MCP_UPSTREAM_AUTH_ENV_MAX 63
#define MCP_UPSTREAM_CIDR_MAX 49
#define MCP_UPSTREAM_TOOLS_DEFAULT 8
#define MCP_UPSTREAM_TOOLS_MAX 64
#define MCP_TOOLS_MAX (MCP_UPSTREAMS_MAX * MCP_UPSTREAM_TOOLS_MAX)

enum tool_effect { TOOL_EFFECT_UNKNOWN, TOOL_READ_ONLY, TOOL_IDEMPOTENT_WRITE, TOOL_NON_IDEMPOTENT_WRITE };

struct route_tool {
    char public_name[MCP_NAME_MAX + 1];
    char upstream_name[MCP_NAME_MAX + 1];
    enum tool_effect effect;
};

struct route_binding {
    char server[MCP_SERVER_ID_MAX + 1];
    char address[MCP_UPSTREAM_IP_MAX + 1];
    char tls_name[MCP_UPSTREAM_TLS_NAME_MAX + 1];
    char auth_env[MCP_UPSTREAM_AUTH_ENV_MAX + 1];
    char dns_cidr[MCP_UPSTREAM_CIDR_MAX + 1];
    unsigned char dns_network[16];
    int dns_family;
    unsigned dns_prefix;
    unsigned max_active;
    unsigned catalog_cache_ms;
    size_t tool_count;
    struct route_tool tools[MCP_UPSTREAM_TOOLS_MAX];
};

struct route_config {
    char version[33];
    char policy_version[33];
    char catalog_version[33];
    char fault_rule_version[33];
    char authorization_generation[33];
    unsigned ports[MCP_UPSTREAMS_MAX];
    bool legacy_upstream[MCP_UPSTREAMS_MAX];
    bool https_upstream[MCP_UPSTREAMS_MAX];
    struct route_binding bindings[MCP_UPSTREAMS_MAX];
    bool registry;
};

struct route_document {
    size_t length;
    unsigned char bytes[MCP_ROUTE_CONFIG_BYTES + 1];
};

bool route_document_read(struct route_document *document, const char *path);
bool route_config_parse(struct route_config *out, const struct route_document *document);
bool route_config_load(struct route_config *out, const char *file,
                       unsigned documents_port, unsigned operations_port,
                       struct route_document *document);
bool route_config_known_tool(const struct route_config *config, const char *name);
bool route_pinned_address(const char *value);
bool route_registry_tool_name(const char *name);
const char *route_effect_name(enum tool_effect effect);
bool route_effect_requires_full(enum tool_effect effect);

#endif
