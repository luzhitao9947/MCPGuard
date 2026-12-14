#define _POSIX_C_SOURCE 200809L
#include "admin_web.h"
#include "protocol.h"

#include <event2/buffer.h>
#include <fcntl.h>
#include <errno.h>
#include <stdlib.h>
#include <stdint.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

enum { HTML, SCRIPT, STYLE, ASSET_COUNT };

struct web_asset {
    char *bytes;
    size_t length;
};

struct admin_web {
    struct web_asset assets[ASSET_COUNT];
};

static bool load_asset(struct web_asset *asset, int directory, const char *name, size_t maximum)
{
    int fd = openat(directory, name, O_RDONLY | O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK);
    if (fd < 0) {
        return false;
    }
    struct stat info;
    bool ok = fstat(fd, &info) == 0 && S_ISREG(info.st_mode) && info.st_size > 0 && (uint64_t)info.st_size <= maximum;
    if (ok) {
        asset->length = (size_t)info.st_size;
        asset->bytes = malloc(asset->length);
        size_t used = 0;
        while (asset->bytes && used < asset->length) {
            ssize_t amount = read(fd, asset->bytes + used, asset->length - used);
            if (amount < 0 && errno == EINTR) {
                continue;
            }
            if (amount <= 0) {
                break;
            }
            used += (size_t)amount;
        }
        ok = used == asset->length;
    }
    close(fd);
    return ok;
}

struct admin_web *admin_web_load(const char *root)
{
    struct admin_web *web = calloc(1, sizeof(*web));
    int directory = open(root, O_RDONLY | O_DIRECTORY | O_CLOEXEC | O_NOFOLLOW);
    int assets = directory >= 0 ? openat(directory, "assets", O_RDONLY | O_DIRECTORY | O_CLOEXEC | O_NOFOLLOW) : -1;
    bool ok = web && assets >= 0 &&
              load_asset(&web->assets[HTML], directory, "index.html", 16384) &&
              load_asset(&web->assets[SCRIPT], assets, "main.js", 2U * 1024 * 1024) &&
              load_asset(&web->assets[STYLE], assets, "main.css", 65536);
    if (assets >= 0) {
        close(assets);
    }
    if (directory >= 0) {
        close(directory);
    }
    if (!ok) {
        admin_web_free(web);
        return NULL;
    }
    return web;
}

void admin_web_free(struct admin_web *web)
{
    if (web) {
        for (size_t i = 0; i < ASSET_COUNT; i++) {
            free(web->assets[i].bytes);
        }
        free(web);
    }
}

json_object *admin_evidence_load(const char *root)
{
    static const char *const inputs[] = {"workflow.json", "trace.json", "experiments.json"};
    static const char *const keys[] = {"workflow", "trace", "experiments"};
    int directory = open(root, O_RDONLY | O_DIRECTORY | O_CLOEXEC | O_NOFOLLOW);
    if (directory < 0) {
        return NULL;
    }
    json_object *evidence = json_object_new_object();
    for (size_t i = 0; evidence && i < sizeof(inputs) / sizeof(inputs[0]); i++) {
        struct web_asset asset = {0};
        bool ok = load_asset(&asset, directory, inputs[i], 256U * 1024);
        json_object *record = ok ? mcp_parse(asset.bytes, asset.length) : NULL;
        free(asset.bytes);
        if (!json_object_is_type(record, json_type_object) || json_object_object_add(evidence, keys[i], record) != 0) {
            json_object_put(record);
            json_object_put(evidence);
            evidence = NULL;
        }
    }
    close(directory);
    return evidence;
}
bool admin_web_serve(const struct admin_web *web, struct evhttp_request *request)
{
    if (!web) {
        return false;
    }
    static const char *const paths[] = {"/", "/assets/main.js", "/assets/main.css"};
    static const char *const types[] = {"text/html; charset=utf-8", "text/javascript", "text/css"};
    const char *uri = evhttp_request_get_uri(request);
    /* Browsers request this automatically, without management credentials. */
    if (!strcmp(uri, "/favicon.ico") && evhttp_request_get_command(request) == EVHTTP_REQ_GET) {
        evhttp_send_reply(request, 204, NULL, NULL);
        return true;
    }
    size_t index = 0;
    while (index < ASSET_COUNT && strcmp(paths[index], uri)) {
        index++;
    }
    if (index == ASSET_COUNT) {
        return false;
    }
    if (evhttp_request_get_command(request) != EVHTTP_REQ_GET) {
        evhttp_send_error(request, 405, NULL);
        return true;
    }
    const struct web_asset *asset = &web->assets[index];
    struct evbuffer *out = evbuffer_new();
    if (!out || evbuffer_add_reference(out, asset->bytes, asset->length, NULL, NULL) != 0) {
        evhttp_send_error(request, 500, NULL);
    } else {
        struct evkeyvalq *headers = evhttp_request_get_output_headers(request);
        evhttp_add_header(headers, "Content-Type", types[index]);
        evhttp_add_header(headers, "Cache-Control", "no-store");
        evhttp_add_header(headers, "X-Content-Type-Options", "nosniff");
        evhttp_add_header(headers, "Content-Security-Policy",
                          "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                          "object-src 'none'; base-uri 'none'; frame-ancestors 'none'");
        evhttp_send_reply(request, 200, NULL, out);
    }
    if (out) {
        evbuffer_free(out);
    }
    return true;
}
