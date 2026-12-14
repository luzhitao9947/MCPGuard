#define _POSIX_C_SOURCE 200809L
#include <curl/curl.h>
#include <dlfcn.h>
#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

/* Test-only observation of the modern gateway's Reactor-owned easy handles.
 * Never access URL, headers, credentials, private data contents, or certificate text. */
struct handle_record {
    CURL *easy;
    CURLM *multi;
    char *owner;
    unsigned id;
};

static _Thread_local struct handle_record handles[64];
static _Thread_local unsigned serial;

static void resolve(void *destination, const char *name)
{
    void *symbol = dlsym(RTLD_NEXT, name);
    if (!symbol) {
        _exit(120);
    }
    memcpy(destination, &symbol, sizeof(symbol));
}

static struct handle_record *record(CURL *easy)
{
    for (size_t i = 0; i < sizeof(handles) / sizeof(handles[0]); i++) {
        if (handles[i].easy == easy) {
            return &handles[i];
        }
    }
    return NULL;
}

static void observe(const char *event, const struct handle_record *item, int valid)
{
    const char *path = getenv("MCPGUARD_TEST_EASY_OBSERVATIONS");
    if (!path) {
        return;
    }
    int fd = open(path, O_WRONLY | O_APPEND | O_CREAT | O_NOFOLLOW | O_CLOEXEC, 0600);
    if (fd < 0) {
        _exit(121);
    }
    long status = -1, verify = -1, connections = -1, port = -1, local_port = -1;
    if (item && !strcmp(event, "remove")) {
        curl_easy_getinfo(item->easy, CURLINFO_RESPONSE_CODE, &status);
        curl_easy_getinfo(item->easy, CURLINFO_SSL_VERIFYRESULT, &verify);
        curl_easy_getinfo(item->easy, CURLINFO_NUM_CONNECTS, &connections);
        curl_easy_getinfo(item->easy, CURLINFO_PRIMARY_PORT, &port);
        curl_easy_getinfo(item->easy, CURLINFO_LOCAL_PORT, &local_port);
    }
    struct timespec wall, mono;
    clock_gettime(CLOCK_REALTIME, &wall);
    clock_gettime(CLOCK_MONOTONIC, &mono);
    int written = dprintf(fd, "{\"event\":\"%s\",\"handle\":%u,\"valid\":%d,"
        "\"wall_ns\":%lld%09ld,\"mono_ns\":%lld%09ld,\"http\":%ld,\"tls_verify_result\":%ld,"
        "\"new_connections\":%ld,\"peer_port\":%ld,\"local_port\":%ld}\n",
        event, item ? item->id : 0, valid, (long long)wall.tv_sec, wall.tv_nsec,
        (long long)mono.tv_sec, mono.tv_nsec, status, verify, connections, port, local_port);
    if (close(fd) || written <= 0) {
        _exit(122);
    }
}

CURL *curl_easy_init(void)
{
    CURL *(*next)(void);
    _Static_assert(sizeof(next) == sizeof(void *), "POSIX function pointer size");
    resolve(&next, "curl_easy_init");
    CURL *easy = next();
    struct handle_record *item = record(NULL);
    int valid = easy && item && !record(easy);
    if (valid) {
        *item = (struct handle_record){.easy = easy, .id = ++serial};
    }
    observe("init", item, valid);
    return easy;
}

CURLMcode curl_multi_add_handle(CURLM *multi, CURL *easy)
{
    CURLMcode (*next)(CURLM *, CURL *);
    resolve(&next, "curl_multi_add_handle");
    struct handle_record *item = record(easy);
    int valid = item && !item->multi && curl_easy_getinfo(easy, CURLINFO_PRIVATE, &item->owner) == CURLE_OK && item->owner;
    CURLMcode result = next(multi, easy);
    if (item && result == CURLM_OK) {
        item->multi = multi;
    }
    observe("add", item, valid && result == CURLM_OK);
    return result;
}

CURLMcode curl_multi_remove_handle(CURLM *multi, CURL *easy)
{
    CURLMcode (*next)(CURLM *, CURL *);
    resolve(&next, "curl_multi_remove_handle");
    struct handle_record *item = record(easy);
    char *owner = NULL;
    int valid = item && item->multi == multi &&
        curl_easy_getinfo(easy, CURLINFO_PRIVATE, &owner) == CURLE_OK && item->owner == owner;
    CURLMcode result = next(multi, easy);
    observe("remove", item, valid && result == CURLM_OK);
    if (item && result == CURLM_OK) {
        item->multi = NULL;
    }
    return result;
}

void curl_easy_cleanup(CURL *easy)
{
    void (*next)(CURL *);
    resolve(&next, "curl_easy_cleanup");
    struct handle_record *item = record(easy);
    observe("cleanup", item, item && !item->multi);
    if (item) {
        *item = (struct handle_record){0};
    }
    next(easy);
}
