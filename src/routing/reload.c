#define _POSIX_C_SOURCE 200809L
#include "route_reload.h"
#include "admin_experiments.h"
#include "admin_web.h"
#include "live_calls.h"
#include "baseline.h"
#include "control_audit.h"
#include "security.h"
#include "fault.h"

#include <event2/buffer.h>
#include <event2/keyvalq_struct.h>
#include <errno.h>
#include <openssl/sha.h>
#include <openssl/rand.h>
#include <pthread.h>
#include <signal.h>
#include <sqlite3.h>
#include <stdlib.h>
#include <stdio.h>
#include <string.h>
#include <strings.h>
#include <sys/socket.h>
#include <unistd.h>

#define WRITE_LEASE_NS UINT64_C(1000000000)

enum operation { RELOAD, ROLLBACK, REVOKE, STOP_FAULTS, APPROVE_PIN, READ_PINS,
                 RUN_EXPERIMENT, CANCEL_EXPERIMENT, POLL_EXPERIMENT };

struct control_job {
    enum operation operation;
    bool administrator;
    uint64_t ticket;
    uint64_t experiment_job;
    unsigned experiment, count;
    char tool[MCP_NAME_MAX + 1];
    char digest[TOOL_DIGEST_SIZE];
};

struct publication {
    struct route_snapshot *snapshot;
    const char *failure_reason;
    struct revocations *revoked;
    json_object *audit_view;
    json_object *pin_view;
    json_object *experiment_jobs, *experiment_result;
    unsigned experiment_slot;
    bool experiment_active, experiment_ok;
    bool faults_stopped;
    bool pin_approved;
    enum operation operation;
};

struct route_reload {
    struct proxy *proxy;
    const char *candidate;
    const char *revoke_file;
    const struct route_config *identity;
    sqlite3 *db;
    struct evhttp *admin;
    struct admin_web *web;
    struct admin_experiments *experiments;
    struct event *experiment_timer;
    json_object *experiment_jobs, *experiment_results[EXPERIMENT_JOB_MAX];
    json_object *experiment_history, *experiment_history_results;
    bool experiment_active;
    json_object *evidence;
    char host[32], origin[40];
    const char *admin_token;
    const char *read_token;
    const char *pin_database;
    json_object *audit_view;
    json_object *pin_view;
    uint64_t submitted, completed;
    char control_epoch[33];
    uint64_t next_pin_refresh_ns;
    const char *result;
    const char *failure_reason;
    struct route_document current, previous;
    int socket[2];
    struct event *hup, *rollback, *revoke, *response;
    pthread_t worker;
    bool started, busy, ticket_pending, write_transition_pending;
};

static bool same_tools(const struct route_config *a, const struct route_config *b)
{
    for (size_t i = 0; i < MCP_UPSTREAMS_MAX; i++) {
        const struct route_binding *left = &a->bindings[i], *right = &b->bindings[i];
        if (left->tool_count != right->tool_count) {
            return false;
        }
        for (size_t j = 0; j < left->tool_count; j++) {
            const struct route_tool *x = &left->tools[j], *y = &right->tools[j];
            if (x->effect != y->effect || strcmp(x->public_name, y->public_name) ||
                strcmp(x->upstream_name, y->upstream_name)) {
                return false;
            }
        }
    }
    return true;
}

static bool compatible(const struct route_config *anchor, const struct route_config *next)
{
    bool live_catalog = anchor->catalog_version[0] != '\0';
    if (!next->registry || (anchor->policy_version[0] == 0) != (next->policy_version[0] == 0) ||
        (anchor->fault_rule_version[0] == 0) != (next->fault_rule_version[0] == 0) ||
        (anchor->authorization_generation[0] == 0) != (next->authorization_generation[0] == 0) ||
        live_catalog != (next->catalog_version[0] != '\0') || (!live_catalog && !same_tools(anchor, next))) {
        return false;
    }
    for (size_t i = 0; i < MCP_UPSTREAMS_MAX; i++) {
        const struct route_binding *a = &anchor->bindings[i];
        const struct route_binding *b = &next->bindings[i];
        if (anchor->ports[i] != next->ports[i] ||
            anchor->legacy_upstream[i] != next->legacy_upstream[i] ||
            anchor->https_upstream[i] != next->https_upstream[i] ||
            strcmp(a->address, b->address) || strcmp(a->tls_name, b->tls_name) ||
            strcmp(a->auth_env, b->auth_env) ||
            strcmp(a->dns_cidr, b->dns_cidr) ||
            strcmp(a->server, b->server)) {
            return false;
        }
    }
    return true;
}

static bool bind_doc(sqlite3_stmt *stmt, int index, const struct route_document *doc)
{
    return (doc->length ? sqlite3_bind_blob(stmt, index, doc->bytes, (int)doc->length, SQLITE_STATIC) :
                          sqlite3_bind_null(stmt, index)) == SQLITE_OK;
}

static bool column_doc(sqlite3_stmt *stmt, int index, struct route_document *doc)
{
    int type = sqlite3_column_type(stmt, index);
    if (type == SQLITE_NULL) {
        doc->length = 0;
        return true;
    }
    if (type != SQLITE_BLOB) {
        return false;
    }
    int size = sqlite3_column_bytes(stmt, index);
    if (size < 1 || size > MCP_ROUTE_CONFIG_BYTES) {
        return false;
    }
    const void *data = sqlite3_column_blob(stmt, index);
    if (!data) {
        return false;
    }
    doc->length = (size_t)size;
    memcpy(doc->bytes, data, doc->length);
    return true;
}

static bool open_state(struct route_reload *control, const char *path,
                       const struct route_document *initial)
{
    if (sqlite3_open_v2(path, &control->db, SQLITE_OPEN_READWRITE | SQLITE_OPEN_CREATE, NULL) != SQLITE_OK) {
        return false;
    }
    const char *filename = sqlite3_db_filename(control->db, "main");
    if (!filename || !*filename) {
        return false;
    }
    sqlite3_limit(control->db, SQLITE_LIMIT_LENGTH, 4 * MCP_ROUTE_CONFIG_BYTES);
    if (sqlite3_exec(control->db,
        "PRAGMA synchronous=FULL;"
        "CREATE TABLE IF NOT EXISTS route_snapshot_v1("
        "id INTEGER PRIMARY KEY CHECK(id=1), active BLOB NOT NULL, previous BLOB)",
        NULL, NULL, NULL) != SQLITE_OK) {
        return false;
    }
    sqlite3_stmt *stmt = NULL;
    bool ok = sqlite3_prepare_v2(control->db,
        "INSERT OR IGNORE INTO route_snapshot_v1(id,active) VALUES(1,?1)",
        -1, &stmt, NULL) == SQLITE_OK &&
        bind_doc(stmt, 1, initial) && sqlite3_step(stmt) == SQLITE_DONE;
    sqlite3_finalize(stmt);
    if (!ok) {
        return false;
    }
    stmt = NULL;
    ok = sqlite3_prepare_v2(control->db,
        "SELECT active,previous FROM route_snapshot_v1 WHERE id=1", -1, &stmt, NULL) == SQLITE_OK &&
         sqlite3_step(stmt) == SQLITE_ROW && column_doc(stmt, 0, &control->current) &&
         column_doc(stmt, 1, &control->previous);
    sqlite3_finalize(stmt);
    return ok;
}

static bool commit(struct route_reload *control, const struct route_document *next,
                   enum operation operation, const struct control_audit *audit)
{
    if (sqlite3_exec(control->db, "BEGIN IMMEDIATE", NULL, NULL, NULL) != SQLITE_OK) {
        return false;
    }
    sqlite3_stmt *stmt = NULL;
    const struct route_document empty = {0};
    const struct route_document *previous = operation == RELOAD ? &control->current : &empty;
    bool ok = sqlite3_prepare_v2(control->db,
        "UPDATE route_snapshot_v1 SET active=?1,previous=?2 WHERE id=1 AND active=?3 AND previous IS ?4",
        -1, &stmt, NULL) == SQLITE_OK &&
        bind_doc(stmt, 1, next) && bind_doc(stmt, 2, previous) &&
        bind_doc(stmt, 3, &control->current) && bind_doc(stmt, 4, &control->previous) &&
        sqlite3_step(stmt) == SQLITE_DONE && sqlite3_changes(control->db) == 1;
    sqlite3_finalize(stmt);
    if (ok && control_audit_append(control->db, audit, true) &&
        sqlite3_exec(control->db, "COMMIT", NULL, NULL, NULL) == SQLITE_OK) {
        return true;
    }
    sqlite3_exec(control->db, "ROLLBACK", NULL, NULL, NULL);
    return false;
}
static struct route_snapshot *load_snapshot(const struct route_reload *control,
                                            const struct route_document *doc)
{
    struct route_snapshot *snapshot = calloc(1, sizeof(*snapshot));
    if (!snapshot) {
        return NULL;
    }
    snapshot->references = 1;
    if (!route_config_parse(&snapshot->config, doc) || !compatible(control->identity, &snapshot->config)) {
        route_snapshot_release(snapshot);
        return NULL;
    }
    if (!snapshot->config.policy_version[0] &&
        !security_policy_matches_routes(control->proxy->security, &snapshot->config)) {
        route_snapshot_release(snapshot);
        return NULL;
    }
    if (snapshot->config.policy_version[0]) {
        snapshot->policy = security_reload_policy(control->proxy->security, &snapshot->config, doc);
        if (!snapshot->policy) {
            route_snapshot_release(snapshot);
            return NULL;
        }
    }
    if (snapshot->config.authorization_generation[0]) {
        snapshot->principals = security_snapshot_principals(&snapshot->config, doc);
        if (!snapshot->principals) {
            route_snapshot_release(snapshot);
            return NULL;
        }
    }
    if (snapshot->config.fault_rule_version[0]) {
        snapshot->faults = fault_load_snapshot(&snapshot->config, doc);
        if (!snapshot->faults) {
            route_snapshot_release(snapshot);
            return NULL;
        }
    }
    unsigned char digest[SHA256_DIGEST_LENGTH];
    if (!SHA256(doc->bytes, doc->length, digest)) {
        route_snapshot_release(snapshot);
        return NULL;
    }
    for (size_t i = 0; i < sizeof(digest); i++) {
        snprintf(snapshot->document_sha256 + i * 2, 3, "%02x", (unsigned int)digest[i]);
    }
    return snapshot;
}

static bool credential_generations_advance(json_object *old, json_object *next)
{
    json_object *before = mcp_field(old, "principals", json_type_array);
    json_object *after = mcp_field(next, "principals", json_type_array);
    if (!before || !after) {
        return false;
    }
    for (size_t i = 0; i < json_object_array_length(after); i++) {
        json_object *entry = json_object_array_get_idx(after, i);
        const char *id = mcp_string(entry, "principal_id", 48);
        for (size_t j = 0; id && j < json_object_array_length(before); j++) {
            json_object *existing = json_object_array_get_idx(before, j);
            const char *existing_id = mcp_string(existing, "principal_id", 48);
            if (existing_id && !strcmp(id, existing_id)) {
                const char *old_digest = mcp_string(existing, "credential_sha256", 64);
                const char *new_digest = mcp_string(entry, "credential_sha256", 64);
                int64_t old_gen = json_object_get_int64(mcp_field(existing, "credential_generation", json_type_int));
                int64_t new_gen = json_object_get_int64(mcp_field(entry, "credential_generation", json_type_int));
                if (!old_digest || !new_digest || new_gen < old_gen ||
                    (strcmp(old_digest, new_digest) && new_gen == old_gen)) {
                    return false;
                }
                break;
            }
        }
    }
    return true;
}

static bool authorization_transition(const struct route_document *previous, const struct route_document *next,
                                     bool rollback)
{
    json_object *old_root = mcp_parse(previous->bytes, previous->length);
    json_object *new_root = mcp_parse(next->bytes, next->length);
    json_object *old = mcp_field(old_root, "authorization", json_type_object);
    json_object *candidate = mcp_field(new_root, "authorization", json_type_object);
    bool valid = old_root && new_root && json_object_equal(old, candidate);
    if (!valid && !rollback && old && candidate) {
        const char *before = mcp_string(old, "authorization_generation", 32);
        const char *after = mcp_string(candidate, "authorization_generation", 32);
        valid = before && after && strcmp(before, after) && credential_generations_advance(old, candidate);
    }
    json_object_put(old_root);
    json_object_put(new_root);
    return valid;
}

static bool valid_successor(const struct route_config *next, const struct route_document *next_doc,
                            const struct route_document *previous)
{
    struct route_config old;
    if (!route_config_parse(&old, previous) || !strcmp(old.version, next->version)) {
        return false;
    }
    if (next->catalog_version[0] && !strcmp(old.catalog_version, next->catalog_version) &&
        !same_tools(&old, next)) {
        return false;
    }
    bool same_policy_version = next->policy_version[0] && !strcmp(old.policy_version, next->policy_version);
    bool same_fault_version = next->fault_rule_version[0] && !strcmp(old.fault_rule_version, next->fault_rule_version);
    if (!same_policy_version && !same_fault_version) {
        return true;
    }
    json_object *old_root = mcp_parse(previous->bytes, previous->length);
    json_object *next_root = mcp_parse(next_doc->bytes, next_doc->length);
    json_object *old_policy = mcp_field(old_root, "policy", json_type_object);
    json_object *next_policy = mcp_field(next_root, "policy", json_type_object);
    bool equal = (!same_policy_version || (old_policy && next_policy && json_object_equal(old_policy, next_policy))) &&
        (!same_fault_version || json_object_equal(mcp_field(old_root, "faults", json_type_object),
                                                  mcp_field(next_root, "faults", json_type_object)));
    json_object_put(old_root);
    json_object_put(next_root);
    return equal;
}

static struct route_snapshot *change(struct route_reload *control, enum operation operation,
                                     const struct control_audit *audit, const char **failure_reason)
{
    struct route_document next = control->previous;
    if (operation == RELOAD && !route_document_read(&next, control->candidate)) {
        *failure_reason = "candidate_unavailable";
        return NULL;
    }
    struct route_snapshot *snapshot = next.length ? load_snapshot(control, &next) : NULL;
    if (!snapshot) {
        *failure_reason = "invalid_snapshot";
        return NULL;
    }
    bool invalid = operation == RELOAD &&
        (!valid_successor(&snapshot->config, &next, &control->current) ||
         (control->previous.length && !valid_successor(&snapshot->config, &next, &control->previous)));
    if (!invalid && snapshot->config.authorization_generation[0]) {
        invalid = !authorization_transition(&control->current, &next, operation == ROLLBACK) ||
            (operation == RELOAD && control->previous.length &&
             !authorization_transition(&control->previous, &next, false));
    }
    if (invalid) {
        *failure_reason = "invalid_transition";
        route_snapshot_release(snapshot);
        return NULL;
    }
    if (!commit(control, &next, operation, audit)) {
        *failure_reason = "persistence_failed";
        route_snapshot_release(snapshot);
        return NULL;
    }
    control->previous = operation == RELOAD ? control->current : (struct route_document){0};
    control->current = next;
    return snapshot;
}

static bool approve_pin(const char *database, const struct control_job *job, const struct control_audit *audit)
{
    sqlite3 *db = NULL;
    bool ok = sqlite3_open_v2(database, &db, SQLITE_OPEN_READWRITE, NULL) == SQLITE_OK &&
        control_audit_open(db) && sqlite3_exec(db, "BEGIN IMMEDIATE", NULL, NULL, NULL) == SQLITE_OK;
    if (ok) {
        ok = baseline_approve_registered(db, job->tool, job->digest) &&
             control_audit_append(db, audit, true) &&
             sqlite3_exec(db, "COMMIT", NULL, NULL, NULL) == SQLITE_OK;
        if (!ok) {
            sqlite3_exec(db, "ROLLBACK", NULL, NULL, NULL);
        }
    }
    sqlite3_close(db);
    return ok;
}
static void *work(void *context)
{
    struct route_reload *control = context;
    static const char *const names[] = {"reload", "rollback", "revoke", "stop_faults", "approve"};
    for (;;) {
        struct control_job job;
        ssize_t size = recv(control->socket[1], &job, sizeof(job), 0);
        if (size < 0 && errno == EINTR) {
            continue;
        }
        if (size != sizeof(job)) {
            return NULL;
        }
        struct publication result = {.operation = job.operation};
        if (job.operation >= RUN_EXPERIMENT) {
            struct control_audit audit = {job.ticket,
                job.operation == RUN_EXPERIMENT ? "experiment_run" : "experiment_cancel", true};
            if (job.operation == POLL_EXPERIMENT) {
                result.experiment_result = admin_experiments_poll(control->experiments, control->db, &result.experiment_slot);
            } else {
                result.experiment_ok = job.operation == RUN_EXPERIMENT ?
                    admin_experiments_run(control->experiments, job.experiment, job.count, control->db, &audit) :
                    admin_experiments_cancel(control->experiments, job.experiment_job, control->db, &audit);
                if (!result.experiment_ok) {
                    control_audit_append(control->db, &audit, false);
                }
                result.audit_view = control_audit_recent(control->db);
            }
            result.experiment_jobs = admin_experiments_jobs(control->experiments, &result.experiment_active);
        } else if (job.operation == READ_PINS) {
            struct route_config config;
            if (route_config_parse(&config, &control->current)) {
                result.pin_view = baseline_registered_pins(control->pin_database, &config);
            }
        } else {
            struct control_audit audit = {job.ticket, names[job.operation], job.administrator};
            if (job.operation == REVOKE) {
                result.revoked = revocation_commit(control->db, control->revoke_file, &audit);
            } else if (job.operation == STOP_FAULTS) {
                result.faults_stopped = control_stop_commit(control->db, &audit);
            } else if (job.operation == APPROVE_PIN) {
                result.pin_approved = approve_pin(control->pin_database, &job, &audit);
                struct route_config routing;
                if (route_config_parse(&routing, &control->current)) {
                    result.pin_view = baseline_registered_pins(control->pin_database, &routing);
                }
                if (result.pin_approved) {
                    control_audit_append(control->db, &audit, true);
                }
            } else {
                result.snapshot = change(control, job.operation, &audit, &result.failure_reason);
            }
            if (!result.snapshot && !result.revoked && !result.faults_stopped && !result.pin_approved) {
                control_audit_append(control->db, &audit, false);
            }
            result.audit_view = control_audit_recent(control->db);
        }
        do {
            size = send(control->socket[1], &result, sizeof(result), MSG_NOSIGNAL);
        } while (size < 0 && errno == EINTR);
        if (size != sizeof(result)) {
            route_snapshot_release(result.snapshot);
            free(result.revoked);
            json_object_put(result.audit_view);
            json_object_put(result.pin_view);
            json_object_put(result.experiment_jobs);
            json_object_put(result.experiment_result);
            return NULL;
        }
    }
}

static bool send_job(struct route_reload *control, const struct control_job *job)
{
    bool tracked = job->operation != READ_PINS && job->operation != POLL_EXPERIMENT;
    if (control->busy || (tracked && control->submitted >= INT64_MAX) ||
        send(control->socket[0], job, sizeof(*job), MSG_DONTWAIT | MSG_NOSIGNAL) != sizeof(*job)) {
        return false;
    }
    control->busy = true;
    control->ticket_pending = tracked;
    if (job->operation == RELOAD || job->operation == ROLLBACK || job->operation == REVOKE) {
        control->proxy->write_lease_until = 0;
        control->write_transition_pending = true;
    }
    if (tracked) {
        control->submitted++;
    }
    return true;
}

static bool enqueue(struct route_reload *control, enum operation operation, bool administrator,
                    const char *tool, const char *digest)
{
    struct control_job job = {.operation = operation, .administrator = administrator,
                              .ticket = control->submitted + 1};
    if (tool && digest) {
        memcpy(job.tool, tool, strlen(tool) + 1);
        memcpy(job.digest, digest, sizeof(job.digest));
    }
    return send_job(control, &job);
}

static void poll_experiments(evutil_socket_t fd, short events, void *context)
{
    (void)fd;
    (void)events;
    struct route_reload *control = context;
    if (control->experiment_active) {
        enqueue(control, POLL_EXPERIMENT, false, NULL, NULL);
    }
}

static void request_change(evutil_socket_t signal_number, short events, void *context)
{
    (void)events;
    struct route_reload *control = context;
    enum operation operation = REVOKE;
    if (signal_number == SIGHUP) {
        operation = RELOAD;
    } else if (signal_number == SIGUSR1) {
        operation = ROLLBACK;
    }
    if (!enqueue(control, operation, false, NULL, NULL)) {
        if (operation == REVOKE) {
            control->proxy->stats.revocation_rejected++;
        } else {
            control->proxy->stats.snapshot_skipped++;
        }
    }
}

static uint64_t experiment_id(json_object *row)
{
    return json_object_get_uint64(mcp_field(row, "job_id", json_type_int));
}

static void refresh_experiment_history(struct route_reload *control, json_object *next)
{
    size_t current_count = json_object_array_length(next);
    size_t prior_count = json_object_array_length(control->experiment_jobs);
    size_t history_count = json_object_array_length(control->experiment_history);
    size_t limit = EXPERIMENT_HISTORY_MAX - current_count;
    json_object *retired = NULL, *result = NULL;
    for (size_t i = 0; i < prior_count && i < current_count; i++) {
        json_object *prior = json_object_array_get_idx(control->experiment_jobs, i);
        if (experiment_id(prior) != experiment_id(json_object_array_get_idx(next, i))) {
            retired = prior;
            result = control->experiment_results[i];
            control->experiment_results[i] = NULL;
            break;
        }
    }
    if (!retired && history_count <= limit) {
        return;
    }
    json_object *rows = json_object_new_array_ext((int)limit), *files = json_object_new_array_ext((int)limit);
    if (!rows || !files) {
        json_object_put(rows);
        json_object_put(files);
        json_object_put(result);
        return;
    }
    if (retired) {
        json_object_object_add(retired, "result_integrity", json_object_new_string("verified"));
    }
    bool inserted = !retired;
    size_t index = 0;
    while (json_object_array_length(rows) < limit && (index < history_count || !inserted)) {
        json_object *entry = json_object_array_get_idx(control->experiment_history, index);
        if (!inserted && (!entry || experiment_id(retired) > experiment_id(entry))) {
            json_object_array_add(rows, json_object_get(retired));
            json_object_array_add(files, json_object_get(result));
            inserted = true;
        } else {
            json_object_array_add(rows, json_object_get(entry));
            json_object_array_add(files, json_object_get(json_object_array_get_idx(control->experiment_history_results, index)));
            index++;
        }
    }
    json_object_put(result);
    json_object_put(control->experiment_history);
    json_object_put(control->experiment_history_results);
    control->experiment_history = rows;
    control->experiment_history_results = files;
}

static void publish_result(evutil_socket_t fd, short events, void *context)
{
    (void)events;
    struct route_reload *control = context;
    struct publication result;
    if (recv(fd, &result, sizeof(result), MSG_DONTWAIT) != sizeof(result)) {
        return;
    }
    control->busy = false;
    control->ticket_pending = false;
    control->write_transition_pending = false;
    if (result.operation >= RUN_EXPERIMENT) {
        if (result.experiment_jobs) {
            refresh_experiment_history(control, result.experiment_jobs);
            json_object_put(control->experiment_jobs);
            control->experiment_jobs = result.experiment_jobs;
            control->experiment_active = result.experiment_active;
        }
        if (result.experiment_result) {
            json_object_put(control->experiment_results[result.experiment_slot]);
            control->experiment_results[result.experiment_slot] = result.experiment_result;
        }
        if (result.operation == POLL_EXPERIMENT) {
            return;
        }
    }
    if (result.operation == READ_PINS || result.operation == APPROVE_PIN) {
        if (result.pin_view) {
            json_object_put(control->pin_view);
            control->pin_view = result.pin_view;
        }
        if (result.operation == READ_PINS) {
            return;
        }
    }
    control->completed = control->submitted;
    if (result.audit_view) {
        json_object_put(control->audit_view);
        control->audit_view = result.audit_view;
    }
    control->result = result.snapshot || result.revoked || result.faults_stopped || result.pin_approved || result.experiment_ok ? "published" : "rejected";
    control->failure_reason = result.failure_reason;
    if (result.operation == APPROVE_PIN || result.operation >= RUN_EXPERIMENT) {
        return;
    }
    if (result.operation == STOP_FAULTS) {
        if (result.faults_stopped) {
            proxy_stop_faults(control->proxy);
        }
        return;
    }
    if (result.operation == REVOKE) {
        if (result.revoked) {
            proxy_revoke(control->proxy, result.revoked);
            control->proxy->stats.revocation_published++;
            free(result.revoked);
        } else {
            control->proxy->stats.revocation_rejected++;
        }
    } else if (result.snapshot) {
        proxy_publish(control->proxy, result.snapshot);
        control->proxy->stats.snapshot_published++;
    } else {
        control->proxy->stats.snapshot_rejected++;
    }
}

static json_object *registered_tools(const struct proxy *proxy)
{
    json_object *servers = json_object_new_array();
    if (!servers) {
        return NULL;
    }
    for (size_t i = 0; i < MCP_UPSTREAMS_MAX; i++) {
        if (!proxy->routing->ports[i]) {
            continue;
        }
        const struct route_binding *binding = &proxy->routing->bindings[i];
        json_object *server = json_object_new_object();
        json_object *tools = json_object_new_array();
        if (!server || !tools) {
            json_object_put(server);
            json_object_put(tools);
            json_object_put(servers);
            return NULL;
        }
        json_object_object_add(server, "id", json_object_new_string(binding->server));
        json_object_object_add(server, "port", json_object_new_int64(proxy->routing->ports[i]));
        json_object_object_add(server, "last_status", json_object_new_int(proxy->stats.upstream_last_status[i]));
        json_object_object_add(server, "circuit", json_object_new_int(proxy->circuits[i].state));
        json_object_object_add(server, "tools", tools);
        for (size_t j = 0; j < binding->tool_count; j++) {
            const char *name = binding->tools[j].public_name;
            json_object *tool = json_object_new_object();
            if (!tool) {
                json_object_put(server);
                json_object_put(servers);
                return NULL;
            }
            json_object_object_add(tool, "name", json_object_new_string(name));
            json_object_object_add(tool, "revoked", json_object_new_boolean(revocation_contains(&proxy->revoked, name)));
            if (json_object_array_add(tools, tool) != 0) {
                json_object_put(tool);
                json_object_put(server);
                json_object_put(servers);
                return NULL;
            }
        }
        if (json_object_array_add(servers, server) != 0) {
            json_object_put(server);
            json_object_put(servers);
            return NULL;
        }
    }
    return servers;
}
static void serve_experiments(struct route_reload *control, struct evhttp_request *request, bool administrator)
{
    const char *uri = evhttp_request_get_uri(request);
    static const char detail[] = "/experiments/jobs/";
    static const char history_prefix[] = "/experiments/history?before=";
    if (!strcmp(uri, "/experiments/history") || !strncmp(uri, history_prefix, sizeof(history_prefix) - 1)) {
        if (evhttp_request_get_command(request) != EVHTTP_REQ_GET) {
            evhttp_send_error(request, 405, NULL);
            return;
        }
        if (evbuffer_get_length(evhttp_request_get_input_buffer(request))) {
            evhttp_send_error(request, 400, NULL);
            return;
        }
        uint64_t before = UINT64_MAX;
        if (strcmp(uri, "/experiments/history")) {
            const char *number = uri + sizeof(history_prefix) - 1;
            size_t length = strlen(number);
            if (!length || length > 19 || *number == '0' || strspn(number, "0123456789") != length) {
                evhttp_send_error(request, 400, NULL);
                return;
            }
            before = (uint64_t)strtoull(number, NULL, 10);
        }
        json_object *reply = json_object_new_object(), *page = json_object_new_array();
        uint64_t last = 0, next = 0;
        if (!reply || !page) {
            json_object_put(reply);
            json_object_put(page);
            evhttp_send_error(request, 500, NULL);
            return;
        }
        for (size_t i = 0; i < json_object_array_length(control->experiment_history); i++) {
            json_object *row = json_object_array_get_idx(control->experiment_history, i);
            uint64_t id = json_object_get_uint64(mcp_field(row, "job_id", json_type_int));
            if (id >= before) {
                continue;
            }
            if (json_object_array_length(page) == EXPERIMENT_JOB_MAX) {
                next = last;
                break;
            }
            json_object_array_add(page, json_object_get(row));
            last = id;
        }
        json_object_object_add(reply, "jobs", page);
        json_object_object_add(reply, "next_before", next ? json_object_new_uint64(next) : NULL);
        evhttp_add_header(evhttp_request_get_output_headers(request), "Cache-Control", "no-store");
        send_json(request, 200, reply);
        return;
    }
    bool catalog = !strcmp(uri, "/experiments"), list = !strcmp(uri, "/experiments/jobs");
    bool run = !strcmp(uri, "/experiments/run"), cancel = false, results = false;
    uint64_t id = 0;
    if (!catalog && !list && !run) {
        if (strncmp(uri, detail, sizeof(detail) - 1)) {
            evhttp_send_error(request, 404, NULL);
            return;
        }
        const char *number = uri + sizeof(detail) - 1;
        size_t digits = strspn(number, "0123456789");
        if (!digits || digits > 19 || number[0] == '0') {
            evhttp_send_error(request, 404, NULL);
            return;
        }
        id = (uint64_t)strtoull(number, NULL, 10);
        const char *suffix = number + digits;
        cancel = !strcmp(suffix, "/cancel");
        results = !strcmp(suffix, "/results");
        if (*suffix && !cancel && !results) {
            evhttp_send_error(request, 404, NULL);
            return;
        }
    }
    bool write = run || cancel;
    if (evhttp_request_get_command(request) != (write ? EVHTTP_REQ_POST : EVHTTP_REQ_GET)) {
        evhttp_send_error(request, 405, NULL);
        return;
    }
    if (write && !administrator) {
        evhttp_send_error(request, 403, NULL);
        return;
    }
    struct evbuffer *input = evhttp_request_get_input_buffer(request);
    size_t size = evbuffer_get_length(input);
    struct control_job job = {.operation = run ? RUN_EXPERIMENT : CANCEL_EXPERIMENT,
        .ticket = control->submitted + 1, .administrator = true, .experiment_job = id};
    bool valid = size == 0;
    if (run && size && size <= 256 &&
        mcp_json_media(evhttp_find_header(evhttp_request_get_input_headers(request), "Content-Type"))) {
        json_object *body = mcp_parse(evbuffer_pullup(input, -1), size);
        valid = admin_experiments_parameters(control->experiments, body, &job.experiment, &job.count);
        json_object_put(body);
    }
    if ((run && !size) || !valid) {
        evhttp_send_error(request, 400, NULL);
        return;
    }
    evhttp_add_header(evhttp_request_get_output_headers(request), "Cache-Control", "no-store");
    evhttp_add_header(evhttp_request_get_output_headers(request), "X-Content-Type-Options", "nosniff");
    json_object *row = NULL;
    bool historic = false;
    size_t slot = 0;
    size_t jobs = json_object_array_length(control->experiment_jobs);
    for (; id && slot < jobs; slot++) {
        json_object *candidate = json_object_array_get_idx(control->experiment_jobs, slot);
        if (json_object_get_uint64(mcp_field(candidate, "job_id", json_type_int)) == id) {
            row = candidate;
            break;
        }
    }
    if (id && !row && !write) {
        for (slot = 0; slot < json_object_array_length(control->experiment_history); slot++) {
            json_object *candidate = json_object_array_get_idx(control->experiment_history, slot);
            if (json_object_get_uint64(mcp_field(candidate, "job_id", json_type_int)) == id) {
                row = candidate;
                historic = true;
                break;
            }
        }
    }
    if (id && !row) {
        evhttp_send_error(request, 404, NULL);
    } else if (write) {
        if (!send_job(control, &job)) {
            evhttp_send_error(request, 409, NULL);
            return;
        }
        json_object *receipt = json_object_new_object();
        json_object_object_add(receipt, "control_epoch", json_object_new_string(control->control_epoch));
        json_object_object_add(receipt, "ticket", json_object_new_uint64(job.ticket));
        json_object_object_add(receipt, "job_id", json_object_new_uint64(id ? id : job.ticket));
        send_json(request, 202, receipt);
    } else if (results) {
        json_object *files = historic ? json_object_array_get_idx(control->experiment_history_results, slot) : control->experiment_results[slot];
        if (files) {
            send_json(request, 200, json_object_get(files));
        } else {
            json_object *empty = json_object_new_object();
            json_object_object_add(empty, "job_id", json_object_new_uint64(id));
            json_object_object_add(empty, "files", json_object_new_object());
            send_json(request, mcp_field(row, "finished_at", json_type_int) ? 200 : 202, empty);
        }
    } else {
        send_json(request, 200, catalog ? admin_experiments_catalog(control->experiments) :
                  json_object_get(list ? control->experiment_jobs : row));
    }
}

static void serve_admin(struct evhttp_request *request, void *context)
{
    struct route_reload *control = context;
    struct evkeyvalq *headers = evhttp_request_get_input_headers(request);
    size_t auth = 0, hosts = 0, origins = 0;
    for (const struct evkeyval *entry = headers->tqh_first; entry; entry = entry->next.tqe_next) {
        auth += strcasecmp(entry->key, "Authorization") == 0;
        hosts += strcasecmp(entry->key, "Host") == 0;
        origins += strcasecmp(entry->key, "Origin") == 0;
    }
    const char *host = evhttp_find_header(headers, "Host");
    const char *origin = evhttp_find_header(headers, "Origin");
    if (auth > 1 || origins > 1 || (origin && (!control->web || strcmp(origin, control->origin))) ||
        ((control->web || control->experiments) && (hosts != 1 || !host || strcmp(host, control->host)))) {
        evhttp_send_error(request, 403, NULL);
        return;
    }
    if (admin_web_serve(control->web, request)) {
        return;
    }
    const char *bearer = evhttp_find_header(headers, "Authorization");
    bool administrator = security_token_matches(control->admin_token, bearer);
    bool reader = security_token_matches(control->read_token, bearer);
    if (auth != 1 || (!administrator && !reader)) {
        evhttp_send_error(request, 401, NULL);
        return;
    }
    struct evbuffer *input = evhttp_request_get_input_buffer(request);
    const char *uri = evhttp_request_get_uri(request);
    struct proxy *proxy = control->proxy;
    if (proxy->write_owner && !strcmp(uri, "/write-lease")) {
        if (!administrator || origin || hosts != 1 || !host || strcmp(host, control->host)) {
            evhttp_send_error(request, 403, NULL);
            return;
        }
        if (evhttp_request_get_command(request) != EVHTTP_REQ_POST) {
            evhttp_send_error(request, 405, NULL);
            return;
        }
        size_t size = evbuffer_get_length(input);
        json_object *intent = size <= 256 && mcp_json_media(evhttp_find_header(headers, "Content-Type")) ?
            mcp_parse(evbuffer_pullup(input, -1), size) : NULL;
        const char *instance = mcp_string(intent, "instance_id", 48);
        const char *config = mcp_string(intent, "config_sha256", 64);
        const char *revocation = mcp_string(intent, "revocation_generation", 64);
        bool valid = json_object_object_length(intent) == 3 && instance && config && revocation;
        bool matches = valid && !control->write_transition_pending &&
            !strcmp(instance, proxy->instance_id) && !strcmp(instance, proxy->write_owner) &&
            !strcmp(config, proxy->snapshot->document_sha256) && !strcmp(revocation, proxy->revoked.generation);
        json_object_put(intent);
        if (!valid) {
            evhttp_send_error(request, 400, NULL);
            return;
        }
        proxy->write_lease_until = matches ? trace_now().mono_ns + WRITE_LEASE_NS : 0;
        evhttp_add_header(evhttp_request_get_output_headers(request), "Cache-Control", "no-store");
        evhttp_send_reply(request, matches ? 204 : 409, NULL, NULL);
        return;
    }
    if (proxy->live && (!strcmp(uri, "/calls") || !strncmp(uri, "/calls?", 7))) {
        live_reply(request, proxy->live, control->control_epoch);
        return;
    }
    if (control->experiments && (!strcmp(uri, "/experiments") || !strncmp(uri, "/experiments/", 13))) {
        serve_experiments(control, request, administrator);
        return;
    }
    bool state = !strcmp(uri, "/state");
    bool audit = !strcmp(uri, "/audit");
    bool metrics = !strcmp(uri, "/metrics") && control->proxy->expose_metrics;
    bool pins = !strcmp(uri, "/pins") && control->pin_database;
    bool evidence = !strcmp(uri, "/evidence") && control->evidence;
    bool read = state || audit || metrics || pins || evidence;
    enum operation operation = RELOAD;
    if (!strcmp(uri, "/reload")) {
        operation = RELOAD;
    } else if (!strcmp(uri, "/rollback")) {
        operation = ROLLBACK;
    } else if (!strcmp(uri, "/revoke") && control->revoke_file) {
        operation = REVOKE;
    } else if (!strcmp(uri, "/approve") && control->pin_database) {
        operation = APPROVE_PIN;
    } else if (!strcmp(uri, "/faults/stop")) {
        operation = STOP_FAULTS;
    } else if (!read) {
        evhttp_send_error(request, 404, NULL);
        return;
    }
    if (evhttp_request_get_command(request) != (read ? EVHTTP_REQ_GET : EVHTTP_REQ_POST)) {
        evhttp_send_error(request, 405, NULL);
        return;
    }
    if (!read && !administrator) {
        evhttp_send_error(request, 403, NULL);
        return;
    }
    json_object *approval = NULL;
    const char *tool = NULL;
    const char *digest = NULL;
    size_t size = evbuffer_get_length(input);
    if (!read && operation == APPROVE_PIN) {
        if (size && size <= 256 && mcp_json_media(evhttp_find_header(headers, "Content-Type"))) {
            approval = mcp_parse(evbuffer_pullup(input, -1), size);
            tool = mcp_string(approval, "tool", MCP_NAME_MAX);
            digest = mcp_string(approval, "digest", TOOL_DIGEST_SIZE - 1);
        }
        if (json_object_object_length(approval) != 2 || !route_config_known_tool(control->proxy->routing, tool) ||
            !digest || strlen(digest) != TOOL_DIGEST_SIZE - 1 ||
            strspn(digest, "0123456789abcdef") != TOOL_DIGEST_SIZE - 1) {
            json_object_put(approval);
            evhttp_send_error(request, 400, NULL);
            return;
        }
    } else if (size) {
        evhttp_send_error(request, 400, NULL);
        return;
    }
    evhttp_add_header(evhttp_request_get_output_headers(request), "Cache-Control", "no-store");
    if (evidence) {
        send_json(request, 200, json_object_get(control->evidence));
        return;
    }
    if (metrics) {
        net_metrics_reply(request, control->proxy);
        return;
    }
    if (pins) {
        uint64_t now = trace_now().mono_ns;
        if (now >= control->next_pin_refresh_ns && enqueue(control, READ_PINS, false, NULL, NULL)) {
            control->next_pin_refresh_ns = now + 500000000;
        }
        if (control->pin_view) {
            send_json(request, 200, json_object_get(control->pin_view));
        } else {
            send_json(request, 202, json_object_new_array());
        }
        return;
    }
    if (audit) {
        send_json(request, 200, json_object_get(control->audit_view));
        return;
    }
    json_object *body = json_object_new_object();
    if (!body) {
        json_object_put(approval);
        evhttp_send_error(request, 500, NULL);
        return;
    }
    json_object_object_add(body, "control_epoch", json_object_new_string(control->control_epoch));
    if (state) {
        const struct route_config *config = control->proxy->routing;
        json_object_object_add(body, "role", json_object_new_string(administrator ? "administrator" : "reader"));
        json_object_object_add(body, "evidence_available", json_object_new_boolean(control->evidence != NULL));
        json_object_object_add(body, "live_calls", json_object_new_boolean(proxy->live != NULL));
        json_object_object_add(body, "experiments_available", json_object_new_boolean(control->experiments != NULL));
        if (control->proxy->instance_id) {
            json_object_object_add(body, "instance_id", json_object_new_string(control->proxy->instance_id));
        }
        json_object_object_add(body, "config_version", json_object_new_string(config->version));
        json_object_object_add(body, "config_sha256", json_object_new_string(control->proxy->snapshot->document_sha256));
        if (config->authorization_generation[0]) {
            json_object_object_add(body, "authorization_generation", json_object_new_string(config->authorization_generation));
        }
        json_object_object_add(body, "policy_version", json_object_new_string(config->policy_version));
        json_object_object_add(body, "catalog_version", json_object_new_string(config->catalog_version));
        json_object_object_add(body, "fault_rule_version", json_object_new_string(config->fault_rule_version));
        json_object_object_add(body, "faults_stopped", json_object_new_boolean(control->proxy->faults_stopped));
        json_object_object_add(body, "upstreams", registered_tools(control->proxy));
        json_object_object_add(body, "revoked_tools", json_object_new_uint64(control->proxy->revoked.count));
        json_object_object_add(body, "revocation_generation", json_object_new_string(control->proxy->revoked.generation));
        if (proxy->write_owner) {
            json_object_object_add(body, "write_owner", json_object_new_string(proxy->write_owner));
            json_object_object_add(body, "write_lease_active",
                                   json_object_new_boolean(trace_now().mono_ns < proxy->write_lease_until));
            json_object_object_add(body, "write_transition_pending", json_object_new_boolean(control->write_transition_pending));
        }
        json_object_object_add(body, "submitted", json_object_new_uint64(control->submitted));
        json_object_object_add(body, "control_pending", json_object_new_boolean(control->ticket_pending));
        json_object_object_add(body, "completed", json_object_new_uint64(control->completed));
        json_object_object_add(body, "result", json_object_new_string(control->result ? control->result : "idle"));
        if (control->failure_reason) {
            json_object_object_add(body, "failure_reason", json_object_new_string(control->failure_reason));
        }
    } else if (enqueue(control, operation, true, tool, digest)) {
        json_object_object_add(body, "ticket", json_object_new_uint64(control->submitted));
    } else {
        json_object_put(body);
        json_object_put(approval);
        evhttp_send_error(request, 409, NULL);
        return;
    }
    json_object_put(approval);
    send_json(request, state ? 200 : 202, body);
}

bool route_admin_listen(struct route_reload *control, unsigned port, const char *token,
                        const char *read_token, const char *web_root, const char *evidence_root)
{
    const char *live = getenv("MCPGUARD_LIVE_CALLS");
    if (live && !strcmp(live, "on") &&
        (!control->proxy->telemetry || !(control->proxy->live = live_calls_open()))) {
        fputs("Live observations require a configured trace log or OTLP sink\n", stderr);
        return false;
    }
    if (web_root && !(control->web = admin_web_load(web_root))) {
        return false;
    }
    if (evidence_root && !(control->evidence = admin_evidence_load(evidence_root))) {
        return false;
    }
    const char *experiment_root = getenv("MCPGUARD_EXPERIMENT_ROOT");
    if (experiment_root) {
        control->experiments = admin_experiments_open(experiment_root);
        control->experiment_jobs = json_object_new_array();
        control->experiment_timer = event_new(control->proxy->base, -1, EV_PERSIST, poll_experiments, control);
        struct timeval interval = {0, 200000};
        if (!control->experiments || !control->experiment_jobs || !control->experiment_timer ||
            !admin_experiments_restore(control->experiments, control->db, &control->submitted,
                                       &control->experiment_history, &control->experiment_history_results) ||
            event_add(control->experiment_timer, &interval) != 0) {
            fputs("Experiment management requires a private result directory and local unprivileged runtime\n", stderr);
            return false;
        }
        control->completed = control->submitted;
    }
    snprintf(control->host, sizeof(control->host), "127.0.0.1:%u", port);
    snprintf(control->origin, sizeof(control->origin), "http://%s", control->host);
    control->admin = evhttp_new(control->proxy->base);
    if (!control->admin) {
        return false;
    }
    control->admin_token = token;
    control->read_token = read_token;
    if (security_mode(control->proxy->security) == SECURITY_FULL) {
        control->pin_database = getenv("MCPGUARD_BASELINES");
    }
    evhttp_set_gencb(control->admin, serve_admin, control);
    evhttp_set_max_body_size(control->admin, 256);
    evhttp_set_max_headers_size(control->admin, 8192);
    evhttp_set_timeout(control->admin, 3);
    return evhttp_bind_socket(control->admin, "127.0.0.1", (ev_uint16_t)port) == 0;
}
void route_reload_close(struct route_reload *control)
{
    if (!control) {
        return;
    }
    if (control->admin) {
        evhttp_free(control->admin);
    }
    admin_web_free(control->web);
    json_object_put(control->evidence);
    if (control->experiment_timer) {
        event_free(control->experiment_timer);
    }
    if (control->hup) {
        event_free(control->hup);
    }
    if (control->rollback) {
        event_free(control->rollback);
    }
    if (control->revoke) {
        event_free(control->revoke);
    }
    if (control->response) {
        event_free(control->response);
    }
    if (control->started) {
        shutdown(control->socket[0], SHUT_WR);
        pthread_join(control->worker, NULL);
        struct publication unpublished;
        if (recv(control->socket[0], &unpublished, sizeof(unpublished), MSG_DONTWAIT) == sizeof(unpublished)) {
            route_snapshot_release(unpublished.snapshot);
            free(unpublished.revoked);
            json_object_put(unpublished.audit_view);
            json_object_put(unpublished.pin_view);
            json_object_put(unpublished.experiment_jobs);
            json_object_put(unpublished.experiment_result);
        }
    }
    if (control->socket[0] >= 0) {
        close(control->socket[0]);
        close(control->socket[1]);
    }
    json_object_put(control->audit_view);
    json_object_put(control->pin_view);
    json_object_put(control->experiment_jobs);
    json_object_put(control->experiment_history);
    json_object_put(control->experiment_history_results);
    for (size_t i = 0; i < EXPERIMENT_JOB_MAX; i++) {
        json_object_put(control->experiment_results[i]);
    }
    admin_experiments_close(control->experiments);
    sqlite3_close(control->db);
    free(control);
}

struct route_reload *route_reload_open(struct proxy *proxy, const struct route_document *initial,
                                       const char *candidate, const char *database, const char *revoke_file)
{
    struct route_reload *control = calloc(1, sizeof(*control));
    if (!control) {
        return NULL;
    }
    control->proxy = proxy;
    control->identity = proxy->routing;
    control->candidate = candidate;
    control->revoke_file = revoke_file;
    control->socket[0] = -1;
    unsigned char epoch[16];
    if (RAND_bytes(epoch, (int)sizeof(epoch)) != 1) {
        free(control);
        return NULL;
    }
    for (size_t i = 0; i < sizeof(epoch); i++) {
        snprintf(control->control_epoch + 2 * i, 3, "%02x", (unsigned int)epoch[i]);
    }
    struct route_snapshot *snapshot = open_state(control, database, initial) &&
                                      revocation_open(control->db, &proxy->revoked) &&
                                      control_audit_open(control->db) &&
                                      control_audit_last_ticket(control->db, &control->submitted) &&
                                      control_stop_read(control->db, &proxy->faults_stopped) ?
                                      load_snapshot(control, &control->current) : NULL;
    if (snapshot) {
        control->audit_view = control_audit_recent(control->db);
    }
    if (snapshot && control->audit_view && socketpair(AF_UNIX, SOCK_SEQPACKET | SOCK_CLOEXEC, 0, control->socket) == 0) {
        control->hup = evsignal_new(proxy->base, SIGHUP, request_change, control);
        control->rollback = evsignal_new(proxy->base, SIGUSR1, request_change, control);
        if (revoke_file) {
            control->revoke = evsignal_new(proxy->base, SIGUSR2, request_change, control);
        }
        control->response = event_new(proxy->base, control->socket[0], EV_READ | EV_PERSIST,
                                      publish_result, control);
        if (control->hup && control->rollback && control->response &&
            (!revoke_file || (control->revoke && event_add(control->revoke, NULL) == 0)) &&
            event_add(control->hup, NULL) == 0 && event_add(control->rollback, NULL) == 0 &&
            event_add(control->response, NULL) == 0 &&
            pthread_create(&control->worker, NULL, work, control) == 0) {
            control->started = true;
            proxy_publish(proxy, snapshot);
            return control;
        }
    }
    route_snapshot_release(snapshot);
    route_reload_close(control);
    return NULL;
}
