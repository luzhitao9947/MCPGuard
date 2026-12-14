#include "fault.h"
#include "catalog_cursor.h"
#include "legacy.h"
#include "live_calls.h"
#include "approval_worker.h"
#include "http_input.h"
#include "proxy.h"
#include "subscriptions.h"
#include "route_reload.h"
#include "security.h"
#include "upstream.h"

#include <curl/curl.h>
#include <event2/buffer.h>
#include <event2/event.h>
#include <event2/http.h>
#include <event2/keyvalq_struct.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>

static void send_protocol_error(struct evhttp_request *request, json_object *id, int code,
                                const char *version)
{
    int status = 400;
    const char *message = "Invalid params";
    json_object *data = NULL;
    switch (code) {
    case -32700:
        message = "Parse error";
        break;
    case -32600:
        message = "Invalid request";
        break;
    case -32601:
        status = 404;
        message = "Method not found";
        break;
    case -32020:
        message = "Missing or mismatched MCP header";
        break;
    case -32022:
        message = "Unsupported protocol version";
        data = json_object_new_object();
        json_object_object_add(data, "supported", mcp_versions());
        if (version && strlen(version) <= 32) {
            json_object_object_add(data, "requested", json_object_new_string(version));
        }
        break;
    default:
        break;
    }
    send_json(request, status, mcp_error(id, code, message, data));
}

static bool duplicate_headers(const struct evkeyvalq *headers, bool legacy)
{
    const char *single[] = {"Origin", "Content-Type", "MCP-Protocol-Version",
                            "Mcp-Method", "Mcp-Name", "Authorization",
                            "Mcp-Session-Id", "Last-Event-ID"};
    size_t limit = sizeof(single) / sizeof(single[0]) - (legacy ? 0U : 2U);
    for (size_t i = 0; i < limit; i++) {
        unsigned count = 0;
        for (const struct evkeyval *item = headers->tqh_first; item; item = item->next.tqe_next) {
            if (strcasecmp(item->key, single[i]) == 0 && ++count > 1) {
                return true;
            }
        }
    }
    return false;
}

static bool valid_framing(struct evhttp_request *http, const struct evkeyvalq *headers)
{
    size_t bytes = evbuffer_get_length(evhttp_request_get_input_buffer(http));
    if (http_input_valid(headers, bytes, MCP_REQUEST_MAX)) {
        return true;
    }
    evhttp_add_header(evhttp_request_get_output_headers(http), "Connection", "close");
    evhttp_send_error(http, 400, NULL);
    return false;
}

static const char *request_trace_header(const struct evkeyvalq *headers)
{
    const char *value = NULL;
    for (const struct evkeyval *h = headers->tqh_first; h; h = h->next.tqe_next) {
        if (strcasecmp(h->key, "traceparent") == 0) {
            if (value) {
                return "";
            }
            value = h->value;
        }
    }
    return value;
}

static void set_response_trace(struct evhttp_request *http, const struct trace *trace)
{
    char value[56];
    struct evkeyvalq *out = evhttp_request_get_output_headers(http);
    evhttp_remove_header(out, "traceparent");
    if (trace_header(trace, value)) {
        evhttp_add_header(out, "traceparent", value);
    }
}

static void serve_request(struct evhttp_request *http, struct proxy *proxy, struct trace *trace,
                          bool *forwarded, const char *incoming)
{
    struct evkeyvalq *headers = evhttp_request_get_input_headers(http);
    const char *uri = evhttp_request_get_uri(http);
    bool legacy = proxy->legacy && strcmp(uri, LEGACY_PATH) == 0;
    if (!legacy && strcmp(uri, "/mcp") != 0) {
        evhttp_send_error(http, 404, NULL);
        return;
    }
    enum evhttp_cmd_type verb = evhttp_request_get_command(http);
    if (verb != EVHTTP_REQ_POST && !(legacy && (verb == EVHTTP_REQ_GET || verb == EVHTTP_REQ_DELETE))) {
        evhttp_add_header(evhttp_request_get_output_headers(http), "Allow", legacy ? "POST, GET, DELETE" : "POST");
        evhttp_send_reply(http, 405, NULL, NULL);
        return;
    }
    if (duplicate_headers(headers, legacy)) {
        evhttp_send_error(http, 400, NULL);
        return;
    }
    if (!valid_framing(http, headers)) {
        return;
    }
    if (evhttp_find_header(headers, "Origin")) {
        evhttp_send_error(http, 403, NULL);
        return;
    }
    const char *authorization = evhttp_find_header(headers, "Authorization");
    const struct principal_store *principals = proxy->snapshot ? proxy->snapshot->principals : NULL;
    bool authorized = security_authenticate(proxy->security, principals, authorization, legacy, &trace->principal);
    if (!authorized) {
        live_invalid_token(trace);
        fputs("security=DENY reason=invalid_token\n", stderr);
        struct trace auth = trace_child(trace, trace->start);
        trace_finish(&auth, "mcp.security.inspect", 1, (struct trace_details){
            .decision = "DENY", .reason = "invalid_token", .failed = true});
        evhttp_add_header(evhttp_request_get_output_headers(http), "WWW-Authenticate", "Bearer");
        evhttp_send_reply(http, 401, NULL, NULL);
        return;
    }
    if (proxy->instance_id) {
        evhttp_add_header(evhttp_request_get_output_headers(http), "Mcpguard-Instance-Id", proxy->instance_id);
    }
    if (trace->principal) {
        evhttp_add_header(evhttp_request_get_output_headers(http), "Mcpguard-Authorization-Generation",
                          trace->principal->generation);
    }
    if (proxy->routing->version[0]) {
        evhttp_add_header(evhttp_request_get_output_headers(http), "Mcpguard-Config-Version",
                          proxy->routing->version);
    }
    if (proxy->routing->policy_version[0]) {
        evhttp_add_header(evhttp_request_get_output_headers(http), "Mcpguard-Policy-Version",
                          proxy->routing->policy_version);
    }
    if (proxy->routing->catalog_version[0]) {
        evhttp_add_header(evhttp_request_get_output_headers(http), "Mcpguard-Catalog-Version",
                          proxy->routing->catalog_version);
    }
    if (proxy->routing->fault_rule_version[0]) {
        evhttp_add_header(evhttp_request_get_output_headers(http), "Mcpguard-Fault-Rule-Version",
                          proxy->routing->fault_rule_version);
    }
    if (legacy && verb != EVHTTP_REQ_POST) {
        legacy_http(proxy, http);
        return;
    }
    if (!mcp_json_media(evhttp_find_header(headers, "Content-Type"))) {
        evhttp_send_error(http, 415, NULL);
        return;
    }
    if (!mcp_accepts_transport(evhttp_find_header(headers, "Accept"))) {
        evhttp_send_error(http, 406, NULL);
        return;
    }

    struct trace_clock validation = trace_now();
    struct evbuffer *buffer = evhttp_request_get_input_buffer(http);
    json_object *root = mcp_parse(evbuffer_pullup(buffer, -1), evbuffer_get_length(buffer));
    if (!root) {
        trace->local_rpc_error = -32700;
        struct trace parse = trace_child(trace, validation);
        trace_finish(&parse, "mcp.protocol.validate", 1, (struct trace_details){.rpc_code = -32700, .failed = true});
        send_protocol_error(http, NULL, -32700, NULL);
        return;
    }
    struct mcp_headers metadata = {
        .version = evhttp_find_header(headers, "MCP-Protocol-Version"),
        .method = evhttp_find_header(headers, "Mcp-Method"),
        .name = evhttp_find_header(headers, "Mcp-Name"),
        .allow_state_continuation = !legacy && proxy->mrtr != NULL,
        .allow_input_responses = !legacy && proxy->mrtr_can_input
    };
    const char *session = NULL;
    live_identify(trace, root, authorization);
    if (legacy && !legacy_post(proxy, http, root, &metadata, &session, &trace->local_rpc_error)) {
        json_object_put(root);
        return;
    }
    struct mcp_request rpc;
    int code = mcp_validate(root, metadata, &rpc);
    if (!incoming && rpc.params) {
        json_object *meta = mcp_field(rpc.params, "_meta", json_type_object);
        trace_adopt(trace, mcp_string(meta, "traceparent", 512));
        set_response_trace(http, trace);
    }
    const char *methods[] = {"server/discover", "ping", "tools/list", "tools/call", "subscriptions/listen"};
    for (size_t i = 0; !code && i < sizeof(methods) / sizeof(methods[0]); i++) {
        if (!strcmp(rpc.method, methods[i])) {
            trace->method = methods[i];
            break;
        }
    }
    if (rpc.name && (!code || (trace->live && rpc.method && !strcmp(rpc.method, "tools/call")))) {
        trace->tool = proxy_tool_name(proxy, rpc.name);
    }
    trace->local_rpc_error = code;
    struct trace validate = trace_child(trace, validation);
    trace_finish(&validate, "mcp.protocol.validate", 1,
                 (struct trace_details){.rpc_code = code, .failed = code != 0});
    if (code != 0) {
        if (!rpc.id && code == -32601) {
            evhttp_send_reply(http, 400, NULL, NULL);
        } else {
            send_protocol_error(http, rpc.id, code, metadata.version);
        }
    } else if (strcmp(rpc.method, "server/discover") == 0) {
        json_object *response = mcp_discover(rpc.id);
        if (proxy->subscriptions && !legacy && (!trace->principal || trace->principal->subscriptions)) {
            json_object *result = mcp_field(response, "result", json_type_object);
            json_object *tools = mcp_field(mcp_field(result, "capabilities", json_type_object), "tools", json_type_object);
            json_object_object_add(tools, "listChanged", json_object_new_boolean(true));
        }
        send_json(http, 200, response);
    } else if (strcmp(rpc.method, "ping") == 0) {
        json_object *response = mcp_discover(rpc.id);
        json_object *result = mcp_field(response, "result", json_type_object);
        json_object_object_del(result, "capabilities");
        json_object_object_del(result, "supportedVersions");
        send_json(http, 200, response);
    } else if (!legacy && proxy->subscriptions && !strcmp(rpc.method, "subscriptions/listen")) {
        if (trace->principal && !trace->principal->subscriptions) {
            trace->local_rpc_error = -32603;
            live_policy(trace, "subscription_not_authorized");
            send_json(http, 403, security_error(rpc.id, "subscription_not_authorized"));
        } else {
            subscriptions_start(proxy->subscriptions, http, &rpc, authorization,
                                trace->principal ? trace->principal->actor : NULL);
        }
    } else {
        bool list = strcmp(rpc.method, "tools/list") == 0;
        bool call = strcmp(rpc.method, "tools/call") == 0;
        json_object *cursor = NULL;
        if (!list && !call) {
            trace->local_rpc_error = -32601;
            send_protocol_error(http, rpc.id, -32601, NULL);
        } else if (call && !trace->principal && !proxy_registered(proxy, rpc.name)) {
            trace->local_rpc_error = -32602;
            send_protocol_error(http, rpc.id, -32602, NULL);
        } else if (list && json_object_object_get_ex(rpc.params, "cursor", &cursor)) {
            json_object *page = catalog_next_page(proxy->catalog_cursors, rpc.params, rpc.id,
                                                  trace->principal, trace_now().mono_ns);
            if (page) {
                live_response(trace, page);
                send_json(http, 200, page);
            } else {
                trace->local_rpc_error = -32602;
                send_protocol_error(http, rpc.id, -32602, NULL);
            }
        } else {
            *forwarded = proxy_forward(proxy, http, root, &rpc, list, trace, session);
        }
    }
    json_object_put(root);
}

static void serve(struct evhttp_request *http, void *context)
{
    struct proxy *proxy = context;
    if (proxy->expose_metrics && !strcmp(evhttp_request_get_uri(http), "/metrics")) {
        struct evkeyvalq *headers = evhttp_request_get_input_headers(http);
        if (!valid_framing(http, headers)) {
            return;
        }
        if (evhttp_request_get_command(http) != EVHTTP_REQ_GET) {
            evhttp_send_error(http, 405, NULL);
        } else if (duplicate_headers(headers, false) || evhttp_find_header(headers, "Origin") ||
                   !security_authorized(proxy->security, evhttp_find_header(headers, "Authorization"))) {
            evhttp_send_error(http, 403, NULL);
        } else {
            net_metrics_reply(http, proxy);
        }
        return;
    }
    const char *incoming = request_trace_header(evhttp_request_get_input_headers(http));
    struct trace trace = trace_root(proxy->telemetry, incoming);
    trace.instance_id = proxy->instance_id;
    memcpy(trace.config_version, proxy->routing->version, sizeof(trace.config_version));
    memcpy(trace.policy_version, proxy->routing->policy_version, sizeof(trace.policy_version));
    memcpy(trace.catalog_version, proxy->routing->catalog_version, sizeof(trace.catalog_version));
    memcpy(trace.fault_rule_version, proxy->routing->fault_rule_version, sizeof(trace.fault_rule_version));
    set_response_trace(http, &trace);
    bool forwarded = false;
    const char *uri = evhttp_request_get_uri(http);
    if (proxy->live && evhttp_request_get_command(http) == EVHTTP_REQ_POST &&
        (!strcmp(uri, "/mcp") || (proxy->legacy && !strcmp(uri, LEGACY_PATH)))) {
        live_begin(proxy->live, &trace, !strcmp(uri, LEGACY_PATH));
    }
    serve_request(http, proxy, &trace, &forwarded, incoming);
    if (!forwarded) {
        int status = evhttp_request_get_response_code(http);
        struct trace_details details = {
            .http_status = status, .rpc_code = trace.local_rpc_error,
            .failed = status >= 400 || trace.local_rpc_error != 0};
        live_finish(&trace, &details);
        trace_finish(&trace, "mcp.gateway.receive", 2, details);
    }
}

static void stop(evutil_socket_t fd, short events, void *context)
{
    (void)fd;
    (void)events;
    event_base_loopbreak(context);
}

static unsigned parse_port(const char *value, bool allow_zero)
{
    char *end = NULL;
    if (!*value || strspn(value, "0123456789") != strlen(value)) {
        return 65536;
    }
    unsigned long number = strtoul(value, &end, 10);
    return *end || number > 65535 || (!allow_zero && !number) ? 65536 : (unsigned)number;
}

static bool valid_instance_id(const char *id)
{
    return id && *id && strlen(id) <= 48 &&
        strspn(id, "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-") == strlen(id);
}

int main(int argc, char **argv)
{
    if ((argc == 4 || argc == 5) && !strcmp(argv[1], "--pin-history")) {
        unsigned port = argc == 5 ? parse_port(argv[4], false) : 0;
        json_object *history = port <= 65535 ? security_pin_history(argv[2], argv[3], port) : NULL;
        if (!history) {
            fputs("Pin history is unavailable for the specified database and tool\n", stderr);
            return EXIT_FAILURE;
        }
        puts(json_object_to_json_string_ext(history, JSON_C_TO_STRING_PLAIN));
        json_object_put(history);
        return EXIT_SUCCESS;
    }
    if (argc == 6 && strcmp(argv[1], "--approve") == 0) {
        unsigned port = parse_port(argv[4], false);
        if (port <= 65535 && security_approve(argv[2], argv[3], port, argv[5])) {
            return EXIT_SUCCESS;
        }
        fputs("Approval failed: no matching pending fingerprint or database unavailable\n", stderr);
        return EXIT_FAILURE;
    }
    if (argc == 5 && !strcmp(argv[1], "--approve-route")) {
        if (security_approve_route(argv[2], argv[3], argv[4])) {
            return EXIT_SUCCESS;
        }
        fputs("Route approval failed: no matching pending fingerprint or invalid arguments\n", stderr);
        return EXIT_FAILURE;
    }
    const char *route_file = getenv("MCPGUARD_ROUTE_CONFIG");
    bool usage_ok = route_file ? argc == 2 : argc == 3 || argc == 4;
    if (!usage_ok) {
        fputs("Usage: mcpguard <listen-port> <documents-port> [operations-port]\n"
              "With MCPGUARD_ROUTE_CONFIG: mcpguard <listen-port>\n", stderr);
        return EXIT_FAILURE;
    }
    unsigned port = parse_port(argv[1], true);
    struct route_config routing;
    struct route_document initial;
    const char *reload_file = getenv("MCPGUARD_ROUTE_RELOAD");
    const char *reload_db = getenv("MCPGUARD_ROUTE_STATE");
    const char *revoke_file = getenv("MCPGUARD_REVOKE");
    unsigned documents = route_file ? 0 : parse_port(argv[2], false);
    unsigned operations = argc == 4 ? parse_port(argv[3], false) : 0;
    if (!route_config_load(&routing, route_file, documents, operations, &initial)) {
        return EXIT_FAILURE;
    }
    const char *upstream_ca = getenv("MCPGUARD_UPSTREAM_CA");
    for (size_t i = 0; i < MCP_UPSTREAMS_MAX; i++) {
        if (routing.https_upstream[i] && (!upstream_ca || !*upstream_ca)) {
            fputs("HTTPS upstreams require MCPGUARD_UPSTREAM_CA\n", stderr);
            return EXIT_FAILURE;
        }
    }
    if ((reload_file || reload_db) &&
        (!routing.registry || !reload_file || !*reload_file || !reload_db || !*reload_db)) {
        fputs("Route reload requires registry config, candidate file and state database\n", stderr);
        return EXIT_FAILURE;
    }
    if (revoke_file && (!*revoke_file || !reload_file)) {
        fputs("Emergency revocation requires dynamic route state and a candidate file\n", stderr);
        return EXIT_FAILURE;
    }
    const char *admin_setting = getenv("MCPGUARD_ADMIN_PORT");
    const char *admin_token = getenv("MCPGUARD_ADMIN_TOKEN");
    const char *read_token = getenv("MCPGUARD_ADMIN_READ_TOKEN");
    const char *web_root = getenv("MCPGUARD_ADMIN_WEB_ROOT");
    const char *evidence_root = getenv("MCPGUARD_ADMIN_EVIDENCE");
    const char *mcp_token = getenv("MCPGUARD_TOKEN");
    unsigned admin_port = admin_setting ? parse_port(admin_setting, false) : 0;
    if ((admin_setting || admin_token || read_token || web_root || evidence_root || getenv("MCPGUARD_EXPERIMENT_ROOT")) &&
        (!reload_file || !admin_port || admin_port > 65535 ||
        !security_token_valid(admin_token) || (mcp_token && !strcmp(admin_token, mcp_token)) ||
        (read_token && (!security_token_valid(read_token) || !strcmp(read_token, admin_token) ||
                       (mcp_token && !strcmp(read_token, mcp_token)))))) {
        fputs("Management requires dynamic route state, a separate token and a loopback port\n", stderr);
        return EXIT_FAILURE;
    }
    bool ports_ok = port <= 65535 && routing.ports[0] && routing.ports[0] != routing.ports[1];
    for (unsigned i = 0; ports_ok && i < MCP_UPSTREAMS_MAX; i++) {
        ports_ok = routing.ports[i] <= 65535 && (!port || port != routing.ports[i]) &&
                   (!admin_port || admin_port != routing.ports[i]);
    }
    if (!ports_ok) {
        fputs("Invalid or duplicate listen/upstream port\n", stderr);
        return EXIT_FAILURE;
    }
    const char *instance_id = getenv("MCPGUARD_INSTANCE_ID");
    if (instance_id && !valid_instance_id(instance_id)) {
        fputs("Invalid MCPGUARD_INSTANCE_ID\n", stderr);
        return EXIT_FAILURE;
    }
    const char *write_owner = getenv("MCPGUARD_WRITE_OWNER");
    if (write_owner && (!valid_instance_id(write_owner) || !instance_id || !admin_port || !routing.authorization_generation[0])) {
        fputs("Write ownership requires an instance id, management and embedded authorization\n", stderr);
        return EXIT_FAILURE;
    }
    struct proxy proxy = {.routing = &routing, .instance_id = instance_id, .write_owner = write_owner};
    if (signal(SIGPIPE, SIG_IGN) == SIG_ERR || curl_global_init(CURL_GLOBAL_DEFAULT) != CURLE_OK) {
        return EXIT_FAILURE;
    }
    proxy.security = security_load(&routing, &initial);
    proxy.faults = proxy.security ? fault_load(&routing, &initial) : NULL;
    if (!proxy.security || !proxy.faults || (write_owner && !security_operations_enabled(proxy.security))) {
        if (proxy.security && proxy.faults) {
            fputs("Write ownership requires the local operation ledger\n", stderr);
        }
        fault_free(proxy.faults);
        security_free(proxy.security);
        curl_global_cleanup();
        return EXIT_FAILURE;
    }
    struct event_base *base = event_base_new();
    proxy.base = base;
    const char *metrics = getenv("MCPGUARD_METRICS");
    proxy.expose_metrics = metrics && !strcmp(metrics, "on");
    proxy.telemetry = telemetry_open();
    proxy.pool = base && (event_base_get_features(base) & EV_FEATURE_EARLY_CLOSE) ?
                 upstream_pool_new(base, &proxy.stats, upstream_ca) : NULL;
    bool full = security_mode(proxy.security) == SECURITY_FULL;
    if (base && full) {
        proxy.approvals = approval_worker_open(base, proxy.security, &proxy.stats);
        if (!proxy.approvals) {
            fputs("Unable to initialize approval worker\n", stderr);
        }
    }
    struct evhttp *server = base ? evhttp_new(base) : NULL;
    struct event *term = base ? evsignal_new(base, SIGTERM, stop, base) : NULL;
    struct event *interrupt = base ? evsignal_new(base, SIGINT, stop, base) : NULL;
    int exit_status = EXIT_FAILURE;
    struct route_reload *reload = NULL;
    if (proxy.pool && (!full || proxy.approvals) && server && term && interrupt && proxy_init(&proxy) && event_add(term, NULL) == 0 && event_add(interrupt, NULL) == 0) {
        evhttp_set_gencb(server, serve, &proxy);
        evhttp_set_max_body_size(server, MCP_REQUEST_MAX);
        evhttp_set_max_headers_size(server, 8192);
        evhttp_set_timeout(server, 5);
        struct evhttp_bound_socket *listener =
            evhttp_bind_socket_with_handle(server, "127.0.0.1", (ev_uint16_t)port);
        struct sockaddr_in address;
        socklen_t length = sizeof(address);
        if (listener && getsockname(evhttp_bound_socket_get_fd(listener),
                                    (struct sockaddr *)&address, &length) == 0) {
            if (reload_file) {
                reload = route_reload_open(&proxy, &initial, reload_file, reload_db, revoke_file);
            }
            if ((!reload_file || reload) && (!admin_port || route_admin_listen(reload, admin_port, admin_token, read_token, web_root, evidence_root))) {
                printf("MCPGuard listening on 127.0.0.1:%u\n", (unsigned)ntohs(address.sin_port));
                fflush(stdout);
                exit_status = event_base_dispatch(base) < 0 ? EXIT_FAILURE : EXIT_SUCCESS;
            } else {
                fputs("Unable to initialize route snapshot state or management listener\n", stderr);
            }
        } else {
            fprintf(stderr, "Unable to bind loopback listener\n");
        }
    }
    if (interrupt) {
        event_free(interrupt);
    }
    if (term) {
        event_free(term);
    }
    route_reload_close(reload);
    proxy_shutdown(&proxy);
    live_calls_close(proxy.live);
    approval_worker_close(proxy.approvals);
    telemetry_close(proxy.telemetry);
    fault_free(proxy.faults);
    security_free(proxy.security);
    upstream_pool_free(proxy.pool);
    if (server) {
        evhttp_free(server);
    }
    legacy_free(proxy.legacy);
    if (base) {
        event_base_free(base);
    }
    curl_global_cleanup();
    return exit_status;
}
