#include "http_input.h"

#include <arpa/inet.h>
#include <event2/keyvalq_struct.h>
#include <string.h>
#include <strings.h>

static bool decimal(const char *text, size_t limit, size_t *number)
{
    size_t value = 0;
    if (!*text) {
        return false;
    }
    for (; *text; text++) {
        if (*text < '0' || *text > '9') {
            return false;
        }
        size_t digit = (size_t)(*text - '0');
        if (value > limit / 10 || (value == limit / 10 && digit > limit % 10)) {
            return false;
        }
        value = value * 10 + digit;
    }
    *number = value;
    return true;
}

static bool authority(const char *value)
{
    if (!value || !*value) {
        return false;
    }
    const char *suffix;
    if (*value == '[') {
        const char *close = strchr(value, ']');
        char address[INET6_ADDRSTRLEN];
        if (!close || close == value + 1 || (size_t)(close - value - 1) >= sizeof(address)) {
            return false;
        }
        size_t length = (size_t)(close - value - 1);
        memcpy(address, value + 1, length);
        address[length] = '\0';
        struct in6_addr bytes;
        if (inet_pton(AF_INET6, address, &bytes) != 1) {
            return false;
        }
        suffix = close + 1;
    } else {
        size_t length = strspn(value, "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-");
        if (!length || length > 253) {
            return false;
        }
        suffix = value + length;
    }
    size_t port = 0;
    return !*suffix || (*suffix == ':' && decimal(suffix + 1, 65535, &port) && port != 0);
}

bool http_input_valid(const struct evkeyvalq *headers, size_t body_bytes, size_t body_limit)
{
    const char *host = NULL, *length = NULL, *encoding = NULL;
    for (const struct evkeyval *field = headers->tqh_first; field; field = field->next.tqe_next) {
        const char **selected = NULL;
        if (!strcasecmp(field->key, "Host")) {
            selected = &host;
        } else if (!strcasecmp(field->key, "Content-Length")) {
            selected = &length;
        } else if (!strcasecmp(field->key, "Transfer-Encoding")) {
            selected = &encoding;
        }
        if (selected) {
            if (*selected) {
                return false;
            }
            *selected = field->value;
        }
    }
    if (!authority(host) || body_bytes > body_limit) {
        return false;
    }
    if (encoding) {
        return !length && !strcasecmp(encoding, "chunked");
    }
    size_t declared = 0;
    return (!length || decimal(length, body_limit, &declared)) && body_bytes == declared;
}
