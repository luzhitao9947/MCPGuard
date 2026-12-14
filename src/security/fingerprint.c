#include "security.h"

#include <math.h>
#include <openssl/evp.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static bool hash_bytes(EVP_MD_CTX *hash, const void *bytes, size_t size)
{
    return EVP_DigestUpdate(hash, bytes, size) == 1;
}

static bool hash_string(EVP_MD_CTX *hash, const char *str, size_t size)
{
    char length[32];
    int count = snprintf(length, sizeof(length), "%zu:", size);
    return count > 0 && (size_t)count < sizeof(length) &&
           hash_bytes(hash, length, (size_t)count) && hash_bytes(hash, str, size);
}

static int key_order(const void *left, const void *right)
{
    return strcmp(*(const char * const *)left, *(const char * const *)right);
}

static bool hash_value(EVP_MD_CTX *hash, json_object *value)
{
    enum json_type type = json_object_get_type(value);
    char marker = (char)('0' + (int)type);
    if (!hash_bytes(hash, &marker, 1)) {
        return false;
    }
    switch (type) {
    case json_type_null:
        return true;
    case json_type_string:
        return hash_string(hash, json_object_get_string(value),
                           (size_t)json_object_get_string_len(value));
    case json_type_object: {
        size_t count = (size_t)json_object_object_length(value);
        const char **keys = calloc(count ? count : 1, sizeof(*keys));
        if (!keys) {
            return false;
        }
        size_t index = 0;
        json_object_object_foreach(value, key, child) {
            (void)child;
            keys[index++] = key;
        }
        qsort(keys, count, sizeof(*keys), key_order);
        bool ok = true;
        for (size_t i = 0; i < count && ok; i++) {
            json_object *field = NULL;
            json_object_object_get_ex(value, keys[i], &field);
            ok = hash_string(hash, keys[i], strlen(keys[i])) && hash_value(hash, field);
        }
        free(keys);
        return ok && hash_bytes(hash, "}", 1);
    }
    case json_type_array:
        for (size_t i = 0; i < json_object_array_length(value); i++) {
            if (!hash_value(hash, json_object_array_get_idx(value, i))) {
                return false;
            }
        }
        return hash_bytes(hash, "]", 1);
    case json_type_double: {
        double number = json_object_get_double(value);
        if (!isfinite(number)) {
            return false;
        }
        char numeric[64];
        int count = snprintf(numeric, sizeof(numeric), "%a", number == 0 ? 0.0 : number);
        return count > 0 && (size_t)count < sizeof(numeric) &&
               hash_string(hash, numeric, (size_t)count);
    }
    default: {
        const char *text = json_object_to_json_string_ext(value, JSON_C_TO_STRING_PLAIN);
        return text && hash_string(hash, text, strlen(text));
    }
    }
}

static bool digest_tool(json_object *definition, const char *binding, char output[TOOL_DIGEST_SIZE])
{
    static const char domain[] = "MCPGuard tool fingerprint v1";
    static const char scoped[] = "MCPGuard bound upstream fingerprint v1";
    EVP_MD_CTX *hash = EVP_MD_CTX_new();
    unsigned char digest[EVP_MAX_MD_SIZE];
    unsigned length = 0;
    bool ok = hash && EVP_DigestInit_ex(hash, EVP_sha256(), NULL) == 1 &&
              (binding ? hash_bytes(hash, scoped, sizeof(scoped)) &&
                         hash_string(hash, binding, strlen(binding)) :
                         hash_bytes(hash, domain, sizeof(domain))) &&
              hash_value(hash, definition) &&
              EVP_DigestFinal_ex(hash, digest, &length) == 1 && length == 32;
    EVP_MD_CTX_free(hash);
    if (!ok) {
        return false;
    }
    static const char hex[] = "0123456789abcdef";
    for (unsigned i = 0; i < length; i++) {
        output[2 * i] = hex[digest[i] >> 4];
        output[2 * i + 1] = hex[digest[i] & 15];
    }
    output[64] = '\0';
    return true;
}

bool tool_digest(json_object *definition, char output[TOOL_DIGEST_SIZE])
{
    return digest_tool(definition, NULL, output);
}

bool tool_route_digest(json_object *definition, const char *binding, char output[TOOL_DIGEST_SIZE])
{
    return digest_tool(definition, binding, output);
}
