#include "param_headers.h"
#include "protocol.h"

#include <event2/keyvalq_struct.h>
#include <inttypes.h>
#include <openssl/evp.h>
#include <stdio.h>
#include <string.h>
#include <strings.h>

#define BASE64_PREFIX "=?base64?"
#define BASE64_SUFFIX "?="
#define BASE64_PREFIX_LEN (sizeof(BASE64_PREFIX) - 1)
#define BASE64_SUFFIX_LEN (sizeof(BASE64_SUFFIX) - 1)

static bool sentinel(const char *value, size_t length)
{
    return length >= BASE64_PREFIX_LEN + BASE64_SUFFIX_LEN &&
        !memcmp(value, BASE64_PREFIX, BASE64_PREFIX_LEN) &&
        !memcmp(value + length - BASE64_SUFFIX_LEN, BASE64_SUFFIX, BASE64_SUFFIX_LEN);
}

static void encode(char *out, const char *value, size_t length)
{
    memcpy(out, BASE64_PREFIX, BASE64_PREFIX_LEN);
    int encoded = EVP_EncodeBlock((unsigned char *)out + BASE64_PREFIX_LEN,
                                  (const unsigned char *)value, (int)length);
    memcpy(out + BASE64_PREFIX_LEN + (size_t)encoded, BASE64_SUFFIX, sizeof(BASE64_SUFFIX));
}

static bool prepare_value(struct mcp_param_header *entry, json_object *value)
{
    if (json_object_is_type(value, json_type_int)) {
        int64_t number = json_object_get_int64(value);
        if (number < -INT64_C(9007199254740991) || number > INT64_C(9007199254740991)) {
            return false;
        }
        snprintf(entry->value, sizeof(entry->value), "%" PRId64, number);
    } else if (json_object_is_type(value, json_type_boolean)) {
        strcpy(entry->value, json_object_get_boolean(value) ? "true" : "false");
    } else if (json_object_is_type(value, json_type_string)) {
        const char *string = json_object_get_string(value);
        size_t length = (size_t)json_object_get_string_len(value);
        if (length > MCP_PARAM_VALUE_MAX) {
            return false;
        }
        bool plain = !sentinel(string, length) && (!length ||
            ((unsigned char)string[0] > 0x20 && (unsigned char)string[length - 1] > 0x20));
        for (size_t i = 0; plain && i < length; i++) {
            unsigned char c = (unsigned char)string[i];
            plain = c == '\t' || (c >= 0x20 && c <= 0x7e);
        }
        if (plain) {
            memcpy(entry->value, string, length + 1);
        } else {
            encode(entry->value, string, length);
        }
    } else {
        return false;
    }
    entry->present = true;
    return true;
}

static bool collect(json_object *schema, json_object *args, struct mcp_param_headers *headers)
{
    json_object *properties = mcp_field(schema, "properties", json_type_object);
    if (!properties) {
        return true;
    }
    json_object_object_foreach(properties, key, child) {
        json_object *value = NULL;
        if (json_object_is_type(args, json_type_object)) {
            json_object_object_get_ex(args, key, &value);
        }
        if (json_object_object_get_ex(child, "x-mcp-header", NULL)) {
            const char *name = mcp_string(child, "x-mcp-header", MCP_PARAM_NAME_MAX);
            if (!name || !*name || headers->count == sizeof(headers->entries) / sizeof(headers->entries[0]) ||
                strspn(name, "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ!#$%&'*+-.^_`|~") != strlen(name)) {
                return false;
            }
            struct mcp_param_header *entry = &headers->entries[headers->count];
            snprintf(entry->name, sizeof(entry->name), MCP_PARAM_PREFIX "%s", name);
            for (size_t i = 0; i < headers->count; i++) {
                if (!strcasecmp(entry->name, headers->entries[i].name)) {
                    return false;
                }
            }
            headers->count++;
            if (value && !prepare_value(entry, value)) {
                return false;
            }
        }
        if (!collect(child, value, headers)) {
            return false;
        }
    }
    return true;
}

bool mcp_param_collect(json_object *schema, json_object *arguments, struct mcp_param_headers *headers)
{
    *headers = (struct mcp_param_headers){0};
    return collect(schema, arguments, headers);
}

static bool value_matches(const char *expected, const char *actual)
{
    if (!strcmp(expected, actual)) {
        return true;
    }
    size_t length = strlen(expected);
    if (!sentinel(actual, strlen(actual)) || sentinel(expected, length)) {
        return false;
    }
    /* Compare the canonical encoding of the exact bytes without decoding untrusted input. */
    char encoded[MCP_PARAM_ENCODED_SIZE];
    encode(encoded, expected, length);
    return !strcmp(encoded, actual);
}

bool mcp_param_match(const struct mcp_param_headers *headers, const struct evkeyvalq *wire)
{
    unsigned seen = 0;
    unsigned required = 0;
    for (size_t i = 0; i < headers->count; i++) {
        if (headers->entries[i].present) {
            required |= 1U << i;
        }
    }
    for (const struct evkeyval *item = wire->tqh_first; item; item = item->next.tqe_next) {
        if (strncasecmp(item->key, MCP_PARAM_PREFIX, sizeof(MCP_PARAM_PREFIX) - 1)) {
            continue;
        }
        size_t i = 0;
        while (i < headers->count && strcasecmp(item->key, headers->entries[i].name)) {
            i++;
        }
        unsigned bit = 1U << i;
        if (i == headers->count || !(required & bit) || (seen & bit) ||
            !value_matches(headers->entries[i].value, item->value)) {
            return false;
        }
        seen |= bit;
    }
    return seen == required;
}
