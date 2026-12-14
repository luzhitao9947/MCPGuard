#define _GNU_SOURCE
#include "admin_experiments.h"
#include "control_audit.h"
#include "protocol.h"
#include "trace.h"

#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <openssl/sha.h>
#include <signal.h>
#include <sqlite3.h>
#include <spawn.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

enum job_state { QUEUED, RUNNING, SUCCEEDED, FAILED, CANCELLED, TIMED_OUT };
static const char *const states[] = {"QUEUED", "RUNNING", "SUCCEEDED", "FAILED", "CANCELLED", "TIMED_OUT"};
static const struct experiment {
    const char *id, *parameter;
    unsigned minimum, maximum, deadline;
} catalog[] = {
    {"stream", "per_case", 1, 4, 90}, {"security", NULL, 0, 0, 120},
    {"resilience", NULL, 0, 0, 120}, {"workflow", NULL, 0, 0, 60},
    {"performance", "count", 4, 8, 180}, {"diagnosis", NULL, 0, 0, 60},
    {"operations", NULL, 0, 0, 90},
    {"course", "step", 1, 5, 15},
};

struct experiment_job {
    uint64_t id, expires, kill_after;
    time_t created, started, finished;
    enum job_state state, stop;
    unsigned experiment, count;
    int descriptor, status;
    pid_t pid;
    bool exited, dirty;
    char directory[PATH_MAX];
};

struct admin_experiments {
    char *directory, *binary, *baseline, *raw_pattern;
    bool course;
    unsigned used;
    struct experiment_job jobs[EXPERIMENT_JOB_MAX];
};

static json_object *job_row(const struct experiment_job *job);
static bool store_job(sqlite3 *db, const struct experiment_job *job, json_object *result);

static char *optional_binary(const char *setting)
{
    const char *path = getenv(setting);
    struct stat info;
    return path && path[0] == '/' && stat(path, &info) == 0 && S_ISREG(info.st_mode) && access(path, X_OK) == 0
           ? realpath(path, NULL) : NULL;
}

struct admin_experiments *admin_experiments_open(const char *directory)
{
    struct stat info;
    if (!directory || directory[0] != '/' || geteuid() == 0 || lstat(directory, &info) != 0 ||
        !S_ISDIR(info.st_mode) || info.st_uid != geteuid() || (info.st_mode & 077) ||
        strlen(directory) >= PATH_MAX - 64 || access("/usr/bin/python3", X_OK) != 0 ||
        access(MCPGUARD_EXPERIMENT_SCRIPT, R_OK) != 0) {
        return NULL;
    }
    struct admin_experiments *runner = calloc(1, sizeof(*runner));
    if (!runner) {
        return NULL;
    }
    runner->directory = realpath(directory, NULL);
    const char *course = getenv("MCPGUARD_COURSE_DEMO");
    runner->course = course && !strcmp(course, "on");
    runner->binary = realpath("/proc/self/exe", NULL);
    runner->raw_pattern = optional_binary("MCPGUARD_EXPERIMENT_RAW_GATEWAY");
    runner->baseline = optional_binary("MCPGUARD_EXPERIMENT_BASELINE");
    if (!runner->directory || strlen(runner->directory) >= PATH_MAX - 64 || !runner->binary ||
        (getenv("MCPGUARD_EXPERIMENT_BASELINE") && !runner->baseline) ||
        (getenv("MCPGUARD_EXPERIMENT_RAW_GATEWAY") && !runner->raw_pattern)) {
        admin_experiments_close(runner);
        return NULL;
    }
    return runner;
}

static bool available(const struct admin_experiments *runner, const struct experiment *spec)
{
    return (strcmp(spec->id, "course") || runner->course) &&
           (strcmp(spec->id, "security") || runner->raw_pattern) &&
           (strcmp(spec->id, "performance") || runner->baseline);
}

json_object *admin_experiments_catalog(const struct admin_experiments *runner)
{
    json_object *array = json_object_new_array();
    for (size_t i = 0; array && i < sizeof(catalog) / sizeof(*catalog); i++) {
        const struct experiment *spec = &catalog[i];
        if (!runner->course && !strcmp(spec->id, "course")) {
            continue;
        }
        json_object *entry = json_object_new_object();
        if (!entry) {
            json_object_put(array);
            return NULL;
        }
        json_object_object_add(entry, "experiment_id", json_object_new_string(spec->id));
        json_object_object_add(entry, "available", json_object_new_boolean(available(runner, spec)));
        json_object_object_add(entry, "timeout_seconds", json_object_new_int64(spec->deadline));
        if (spec->parameter) {
            json_object_object_add(entry, "parameter", json_object_new_string(spec->parameter));
            json_object_object_add(entry, "minimum", json_object_new_int64(spec->minimum));
            json_object_object_add(entry, "maximum", json_object_new_int64(spec->maximum));
        }
        json_object_array_add(array, entry);
    }
    return array;
}

bool admin_experiments_parameters(const struct admin_experiments *runner, json_object *body,
                                  unsigned *experiment, unsigned *count)
{
    const char *id = mcp_string(body, "experiment_id", 24);
    for (unsigned i = 0; id && i < sizeof(catalog) / sizeof(*catalog); i++) {
        const struct experiment *spec = &catalog[i];
        if (strcmp(id, spec->id)) {
            continue;
        }
        if (!available(runner, spec) || json_object_object_length(body) != (spec->parameter ? 2 : 1)) {
            return false;
        }
        int64_t number = 0;
        if (spec->parameter) {
            json_object *field = mcp_field(body, spec->parameter, json_type_int);
            if (!field) {
                return false;
            }
            number = json_object_get_int64(field);
            if (number < spec->minimum || number > spec->maximum) {
                return false;
            }
        }
        *experiment = i;
        *count = (unsigned)number;
        return true;
    }
    return false;
}

bool admin_experiments_run(struct admin_experiments *runner, unsigned experiment, unsigned count,
                           struct sqlite3 *db, const struct control_audit *audit)
{
    unsigned active = 0;
    unsigned slot = runner->used;
    for (unsigned i = 0; i < runner->used; i++) {
        const struct experiment_job *job = &runner->jobs[i];
        active += job->state <= RUNNING;
        if (runner->used == EXPERIMENT_JOB_MAX && job->state > RUNNING && !job->dirty &&
            (slot == runner->used || job->id < runner->jobs[slot].id)) {
            slot = i;
        }
    }
    if (slot == EXPERIMENT_JOB_MAX || active >= 2 ||
        sqlite3_exec(db, "BEGIN IMMEDIATE", NULL, NULL, NULL) != SQLITE_OK) {
        return false;
    }
    struct experiment_job job = {.id = audit->ticket, .created = time(NULL),
        .experiment = experiment, .count = count, .descriptor = -1};
    if (!store_job(db, &job, NULL) || !control_audit_append(db, audit, true) ||
        sqlite3_exec(db, "COMMIT", NULL, NULL, NULL) != SQLITE_OK) {
        sqlite3_exec(db, "ROLLBACK", NULL, NULL, NULL);
        return false;
    }
    if (slot == runner->used) {
        runner->used++;
    } else if (runner->jobs[slot].descriptor >= 0) {
        close(runner->jobs[slot].descriptor);
    }
    runner->jobs[slot] = job;
    return true;
}

static void terminate(struct experiment_job *job, enum job_state reason)
{
    job->stop = reason;
    job->kill_after = trace_now().mono_ns + 500000000;
    kill(-job->pid, SIGTERM);
}

bool admin_experiments_cancel(struct admin_experiments *runner, uint64_t id,
                              struct sqlite3 *db, const struct control_audit *audit)
{
    for (unsigned i = 0; i < runner->used; i++) {
        struct experiment_job *job = &runner->jobs[i];
        if (job->id != id || job->state > RUNNING || job->stop) {
            continue;
        }
        if (!control_audit_append(db, audit, true)) {
            return false;
        }
        if (job->state == QUEUED) {
            job->state = CANCELLED;
            job->finished = time(NULL);
            job->dirty = !store_job(db, job, NULL);
        } else {
            terminate(job, CANCELLED);
        }
        return true;
    }
    return false;
}

static bool spawn_job(const struct admin_experiments *runner, struct experiment_job *job)
{
    snprintf(job->directory, sizeof(job->directory), "%s/job-%llu-XXXXXX", runner->directory,
             (unsigned long long)job->id);
    if (!mkdtemp(job->directory)) {
        job->directory[0] = '\0';
        return false;
    }
    job->descriptor = open(job->directory, O_DIRECTORY | O_RDONLY | O_CLOEXEC | O_NOFOLLOW);
    if (job->descriptor < 0) {
        return false;
    }
    char out[PATH_MAX + 16], err[PATH_MAX + 16], results[PATH_MAX + 16], count[16], parent[24];
    snprintf(out, sizeof(out), "%s/stdout.log", job->directory);
    snprintf(err, sizeof(err), "%s/stderr.log", job->directory);
    snprintf(results, sizeof(results), "%s/results", job->directory);
    snprintf(count, sizeof(count), "%u", job->count);
    snprintf(parent, sizeof(parent), "%ld", (long)getpid());
    const struct experiment *spec = &catalog[job->experiment];
    char *const argv[] = {"/usr/bin/python3", "-I", "-B", MCPGUARD_EXPERIMENT_SCRIPT, parent, (char *)spec->id,
        runner->binary, results, count, runner->baseline ? runner->baseline : "",
        runner->raw_pattern ? runner->raw_pattern : "", NULL};
    char *const environment[] = {"PATH=/usr/bin:/bin", "LANG=C.UTF-8", "PYTHONDONTWRITEBYTECODE=1", NULL};
    posix_spawn_file_actions_t actions;
    posix_spawnattr_t attributes;
    int action_status = posix_spawn_file_actions_init(&actions);
    int attr_status = posix_spawnattr_init(&attributes);
    sigset_t mask;
    sigemptyset(&mask);
    bool ok = !action_status && !attr_status &&
        posix_spawn_file_actions_addopen(&actions, 0, "/dev/null", O_RDONLY, 0) == 0 &&
        posix_spawn_file_actions_addopen(&actions, 1, out, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW, 0600) == 0 &&
        posix_spawn_file_actions_addopen(&actions, 2, err, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW, 0600) == 0 &&
        posix_spawn_file_actions_addclosefrom_np(&actions, 3) == 0 &&
        posix_spawnattr_setflags(&attributes, POSIX_SPAWN_SETPGROUP | POSIX_SPAWN_SETSIGMASK) == 0 &&
        posix_spawnattr_setpgroup(&attributes, 0) == 0 && posix_spawnattr_setsigmask(&attributes, &mask) == 0 &&
        posix_spawn(&job->pid, argv[0], &actions, &attributes, argv, environment) == 0;
    if (!action_status) {
        posix_spawn_file_actions_destroy(&actions);
    }
    if (!attr_status) {
        posix_spawnattr_destroy(&attributes);
    }
    return ok;
}

static json_object *read_text(int directory, const char *name, size_t maximum, bool truncate)
{
    if (directory < 0) {
        return NULL;
    }
    int fd = openat(directory, name, O_RDONLY | O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK);
    if (fd < 0) {
        return NULL;
    }
    struct stat info;
    json_object *text = NULL;
    if (fstat(fd, &info) == 0 && S_ISREG(info.st_mode) && info.st_size >= 0 &&
        (truncate || (uint64_t)info.st_size <= maximum)) {
        size_t length = (uint64_t)info.st_size > maximum ? maximum : (size_t)info.st_size, used = 0;
        char *buffer = malloc(length + 1);
        while (buffer && used < length) {
            ssize_t n = read(fd, buffer + used, length - used);
            if (n < 0 && errno == EINTR) {
                continue;
            }
            if (n <= 0) {
                break;
            }
            used += (size_t)n;
        }
        if (buffer && used == length) {
            text = json_object_new_string_len(buffer, (int)length);
        }
        free(buffer);
    }
    close(fd);
    return text;
}

static json_object *artifacts(const struct experiment_job *job)
{
    static const char *const names[] = {"summary.json", "manifest.json", "workflow.json", "trace.json", "report.json",
        "streaming_security.csv", "streaming_runs.csv", "security_v2.csv", "resilience_v2.csv", "resilience_runs.csv",
        "performance_v2.csv", "performance_windows.csv", "operations_v2.csv", "telemetry_windows.csv"};
    json_object *view = json_object_new_object();
    if (!view) {
        return NULL;
    }
    json_object_object_add(view, "job_id", json_object_new_uint64(job->id));
    json_object *files = json_object_new_object();
    json_object_object_add(view, "files", files);
    int directory = job->descriptor >= 0 ? openat(job->descriptor, "results",
        O_DIRECTORY | O_RDONLY | O_CLOEXEC | O_NOFOLLOW) : -1;
    size_t remaining = 192 * 1024;
    for (size_t i = 0; files && directory >= 0 && i < sizeof(names) / sizeof(*names); i++) {
        json_object *value = read_text(directory, names[i], remaining > 64 * 1024 ? 64 * 1024 : remaining, false);
        if (value) {
            remaining -= (size_t)json_object_get_string_len(value);
            json_object_object_add(files, names[i], value);
        }
    }
    if (directory >= 0) {
        close(directory);
    }
    return view;
}

static bool reap(struct experiment_job *job, uint64_t now)
{
    if (!job->stop && now >= job->expires) {
        terminate(job, TIMED_OUT);
    }
    siginfo_t info = {0};
    int ready = waitid(P_PID, (id_t)job->pid, &info, WEXITED | WNOHANG | WNOWAIT);
    if (ready != 0 || !info.si_pid) {
        if ((ready == 0 || errno == EINTR) && job->stop && now >= job->kill_after) {
            kill(-job->pid, SIGKILL);
        }
        if (ready == 0 || errno != ECHILD) {
            return false;
        }
    } else {
        /* Keep the leader unreaped until the group signal has been sent. */
        kill(-job->pid, SIGKILL);
        int status;
        if (waitpid(job->pid, &status, WNOHANG) == job->pid) {
            job->exited = true;
            job->status = WIFEXITED(status) ? WEXITSTATUS(status) : 128 + WTERMSIG(status);
        } else {
            return false;
        }
    }
    job->pid = 0;
    job->state = job->stop ? job->stop : (job->exited && !job->status ? SUCCEEDED : FAILED);
    job->finished = time(NULL);
    return true;
}

static json_object *finish_experiment(sqlite3 *db, struct experiment_job *job)
{
    json_object *result = artifacts(job);
    job->dirty = !result || !store_job(db, job, result);
    return result;
}

json_object *admin_experiments_poll(struct admin_experiments *runner, sqlite3 *db, unsigned *slot)
{
    for (unsigned i = 0; i < runner->used; i++) {
        struct experiment_job *job = &runner->jobs[i];
        if (job->state == RUNNING) {
            if (!reap(job, trace_now().mono_ns)) {
                if (job->dirty) {
                    job->dirty = !store_job(db, job, NULL);
                }
                return NULL;
            }
            *slot = i;
            return finish_experiment(db, job);
        }
    }
    unsigned next = runner->used;
    for (unsigned i = 0; i < runner->used; i++) {
        struct experiment_job *job = &runner->jobs[i];
        if (job->state == QUEUED && (next == runner->used || job->id < runner->jobs[next].id)) {
            next = i;
        }
        if (job->dirty && job->state > RUNNING) {
            *slot = i;
            return finish_experiment(db, job);
        }
    }
    if (next < runner->used) {
        struct experiment_job *job = &runner->jobs[next];
        job->started = time(NULL);
        job->expires = trace_now().mono_ns + (uint64_t)catalog[job->experiment].deadline * 1000000000;
        if (spawn_job(runner, job)) {
            job->state = RUNNING;
            job->dirty = !store_job(db, job, NULL);
        } else {
            job->state = FAILED;
            job->finished = time(NULL);
            *slot = next;
            return finish_experiment(db, job);
        }
    }
    return NULL;
}

static json_object *job_row(const struct experiment_job *job)
{
    json_object *row = json_object_new_object();
    if (row) {
        json_object_object_add(row, "job_id", json_object_new_uint64(job->id));
        json_object_object_add(row, "experiment_id", json_object_new_string(catalog[job->experiment].id));
        json_object_object_add(row, "state", json_object_new_string(states[job->state]));
        json_object_object_add(row, "stopping", json_object_new_boolean(job->stop && !job->finished));
        json_object_object_add(row, "created_at", json_object_new_int64(job->created));
        json_object_object_add(row, "started_at", job->started ? json_object_new_int64(job->started) : NULL);
        json_object_object_add(row, "finished_at", job->finished ? json_object_new_int64(job->finished) : NULL);
        json_object_object_add(row, "exit_code", job->exited ? json_object_new_int(job->status) : NULL);
        const char *name = strrchr(job->directory, '/');
        json_object_object_add(row, "result_directory", name ? json_object_new_string(name + 1) : NULL);
        const char *parameter = catalog[job->experiment].parameter;
        if (parameter) {
            json_object_object_add(row, parameter, json_object_new_int64(job->count));
        }
        json_object_object_add(row, "stdout", read_text(job->descriptor, "stdout.log", 2048, true));
        json_object_object_add(row, "stderr", read_text(job->descriptor, "stderr.log", 2048, true));
    }
    return row;
}

json_object *admin_experiments_jobs(const struct admin_experiments *runner, bool *active)
{
    json_object *array = json_object_new_array();
    *active = false;
    for (unsigned i = 0; array && i < runner->used; i++) {
        const struct experiment_job *job = &runner->jobs[i];
        *active |= job->state <= RUNNING || job->dirty;
        if (json_object_array_add(array, job_row(job)) != 0) {
            json_object_put(array);
            return NULL;
        }
    }
    return array;
}

static json_object *artifact_hashes(json_object *result)
{
    json_object *hashes = json_object_new_object();
    json_object *files = mcp_field(result, "files", json_type_object);
    if (hashes && files) {
        json_object_object_foreach(files, name, value) {
            unsigned char hash[SHA256_DIGEST_LENGTH];
            char encoded[SHA256_DIGEST_LENGTH * 2 + 1];
            const unsigned char *content = (const unsigned char *)json_object_get_string(value);
            SHA256(content, (size_t)json_object_get_string_len(value), hash);
            for (size_t i = 0; i < SHA256_DIGEST_LENGTH; i++) {
                snprintf(encoded + i * 2, 3, "%02x", (unsigned)hash[i]);
            }
            json_object_object_add(hashes, name, json_object_new_string(encoded));
        }
    }
    return hashes;
}

static bool store_job(sqlite3 *db, const struct experiment_job *job, json_object *result)
{
    json_object *row = job_row(job), *hashes = artifact_hashes(result);
    sqlite3_stmt *stmt = NULL;
    bool ok = row && hashes && sqlite3_prepare_v2(db,
        "INSERT INTO experiment_history_v1(id,metadata,hashes) VALUES(?1,?2,?3) "
        "ON CONFLICT(id) DO UPDATE SET metadata=excluded.metadata,hashes=excluded.hashes", -1, &stmt, NULL) == SQLITE_OK &&
        sqlite3_bind_int64(stmt, 1, (sqlite3_int64)job->id) == SQLITE_OK &&
        sqlite3_bind_text(stmt, 2, json_object_to_json_string_ext(row, JSON_C_TO_STRING_PLAIN), -1, SQLITE_STATIC) == SQLITE_OK &&
        sqlite3_bind_text(stmt, 3, json_object_to_json_string_ext(hashes, JSON_C_TO_STRING_PLAIN), -1, SQLITE_STATIC) == SQLITE_OK &&
        sqlite3_step(stmt) == SQLITE_DONE;
    sqlite3_finalize(stmt);
    json_object_put(row);
    json_object_put(hashes);
    return ok;
}

bool admin_experiments_restore(const struct admin_experiments *runner, sqlite3 *db, uint64_t *last_ticket,
                               json_object **history, json_object **history_results)
{
    if (sqlite3_exec(db, "CREATE TABLE IF NOT EXISTS experiment_history_v1("
        "id INTEGER PRIMARY KEY, metadata TEXT NOT NULL CHECK(length(metadata)<=32768), hashes TEXT NOT NULL CHECK(length(hashes)<=4096));"
        "CREATE TRIGGER IF NOT EXISTS experiment_history_trim_v1 AFTER INSERT ON experiment_history_v1 BEGIN "
        "DELETE FROM experiment_history_v1 WHERE id IN (SELECT id FROM experiment_history_v1 ORDER BY id DESC LIMIT -1 OFFSET 24); END;",
        NULL, NULL, NULL) != SQLITE_OK) {
        return false;
    }
    *history = json_object_new_array_ext(EXPERIMENT_HISTORY_MAX);
    *history_results = json_object_new_array_ext(EXPERIMENT_HISTORY_MAX);
    sqlite3_stmt *stmt = NULL;
    bool ok = *history && *history_results && sqlite3_prepare_v2(db,
        "SELECT id,metadata,hashes FROM experiment_history_v1 ORDER BY id DESC LIMIT ?1", -1, &stmt, NULL) == SQLITE_OK &&
        sqlite3_bind_int(stmt, 1, EXPERIMENT_HISTORY_MAX) == SQLITE_OK;
    int status = SQLITE_ERROR;
    while (ok && (status = sqlite3_step(stmt)) == SQLITE_ROW) {
        uint64_t id = (uint64_t)sqlite3_column_int64(stmt, 0);
        if (id > *last_ticket) {
            *last_ticket = id;
        }
        json_object *row = mcp_parse(sqlite3_column_text(stmt, 1), (size_t)sqlite3_column_bytes(stmt, 1));
        json_object *expected = mcp_parse(sqlite3_column_text(stmt, 2), (size_t)sqlite3_column_bytes(stmt, 2));
        const char *state = mcp_string(row, "state", 32);
        if (!state || !json_object_is_type(expected, json_type_object) ||
            json_object_get_uint64(mcp_field(row, "job_id", json_type_int)) != id) {
            json_object_put(row);
            json_object_put(expected);
            continue;
        }
        bool interrupted = !strcmp(state, "QUEUED") || !strcmp(state, "RUNNING");
        if (interrupted) {
            json_object_object_add(row, "state", json_object_new_string("INTERRUPTED"));
            json_object_object_add(row, "stopping", json_object_new_boolean(false));
        }
        struct experiment_job disk = {.id = id, .descriptor = -1};
        const char *directory = mcp_string(row, "result_directory", 48);
        if (!interrupted && directory && !strncmp(directory, "job-", 4) &&
            strspn(directory, "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-") == strlen(directory)) {
            snprintf(disk.directory, sizeof(disk.directory), "%s/%s", runner->directory, directory);
            disk.descriptor = open(disk.directory, O_DIRECTORY | O_RDONLY | O_CLOEXEC | O_NOFOLLOW);
        }
        json_object *result = artifacts(&disk);
        if (disk.descriptor >= 0) {
            close(disk.descriptor);
        }
        json_object *actual = artifact_hashes(result);
        bool matched = !interrupted && json_object_equal(expected, actual);
        if (result && !matched) {
            json_object_object_add(result, "files", json_object_new_object());
        }
        json_object_object_add(row, "result_integrity", json_object_new_string(interrupted ? "interrupted" : matched ? "verified" : "mismatch"));
        json_object_put(actual);
        json_object_put(expected);
        json_object_array_add(*history, row);
        json_object_array_add(*history_results, result);
    }
    sqlite3_finalize(stmt);
    return ok && status == SQLITE_DONE && *last_ticket < INT64_MAX;
}

void admin_experiments_close(struct admin_experiments *runner)
{
    if (!runner) {
        return;
    }
    for (unsigned i = 0; i < runner->used; i++) {
        struct experiment_job *job = &runner->jobs[i];
        if (job->pid > 0) {
            kill(-job->pid, SIGKILL);
            while (waitpid(job->pid, NULL, 0) < 0 && errno == EINTR) {}
        }
        if (job->descriptor >= 0) {
            close(job->descriptor);
        }
    }
    free(runner->directory);
    free(runner->binary);
    free(runner->baseline);
    free(runner->raw_pattern);
    free(runner);
}
