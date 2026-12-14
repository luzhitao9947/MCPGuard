#include "catalog_cursor.h"
#include "security.h"

#include <openssl/hmac.h>
#include <openssl/rand.h>
#include <stdlib.h>
#include <string.h>

#define CURSOR_SNAPSHOTS 16U
#define CURSOR_PER_PRINCIPAL 2U
#define CURSOR_CATALOG_BYTES (64U * 1024U)
#define CURSOR_LIFETIME_NS UINT64_C(5000000000)
#define CURSOR_ID_HEX 32U
#define CURSOR_SIGNED_HEX (CURSOR_ID_HEX + 2U)
#define CURSOR_HEX (CURSOR_SIGNED_HEX + 32U)

static const char hex[] = "0123456789abcdef";

struct catalog_cursor {
    json_object *body;
    uint64_t expires;
    unsigned char actor[32];
    unsigned char secret[16];
    char nonce[CURSOR_ID_HEX];
};

struct catalog_cursors {
    unsigned page_size;
    struct catalog_cursor slots[CURSOR_SNAPSHOTS];
};

struct catalog_cursors *catalog_cursors_open(unsigned page_size)
{
    struct catalog_cursors *store = calloc(1, sizeof(*store));
    if (store) {
        store->page_size = page_size;
    }
    return store;
}

static void clear(struct catalog_cursor *entry)
{
    json_object_put(entry->body);
    OPENSSL_cleanse(entry, sizeof(*entry));
}

void catalog_cursors_clear(struct catalog_cursors *store)
{
    for (size_t i = 0; store && i < CURSOR_SNAPSHOTS; i++) {
        clear(&store->slots[i]);
    }
}

void catalog_cursors_close(struct catalog_cursors *store)
{
    catalog_cursors_clear(store);
    free(store);
}

static void encode_hex(char *out, const unsigned char *bytes, size_t count)
{
    for (size_t i = 0; i < count; i++) {
        out[i * 2] = hex[bytes[i] >> 4];
        out[i * 2 + 1] = hex[bytes[i] & 15U];
    }
}

static bool sign_cursor(const struct catalog_cursor *entry, size_t position, char text[CURSOR_HEX + 1])
{
    memcpy(text, entry->nonce, sizeof(entry->nonce));
    text[CURSOR_ID_HEX] = hex[position >> 4];
    text[CURSOR_ID_HEX + 1] = hex[position & 15U];
    unsigned char digest[32];
    if (!HMAC(EVP_sha256(), entry->secret, (int)sizeof(entry->secret),
              (const unsigned char *)text, CURSOR_SIGNED_HEX, digest, NULL)) {
        return false;
    }
    encode_hex(text + CURSOR_SIGNED_HEX, digest, 16);
    text[CURSOR_HEX] = '\0';
    return true;
}

static json_object *page(const struct catalog_cursors *store, const struct catalog_cursor *entry,
                         json_object *id, size_t start)
{
    json_object *all = mcp_field(entry->body, "tools", json_type_array);
    size_t count = json_object_array_length(all);
    size_t end = start + store->page_size < count ? start + store->page_size : count;
    char cursor[CURSOR_HEX + 1];
    if (end < count && !sign_cursor(entry, end, cursor)) {
        return NULL;
    }
    json_object *result = json_object_new_object(), *reply = json_object_new_object();
    json_object *tools = json_object_new_array_ext((int)(end - start));
    if (!result || !reply || !tools) {
        json_object_put(result);
        json_object_put(reply);
        json_object_put(tools);
        return NULL;
    }
    json_object_object_foreach(entry->body, key, value) {
        if (strcmp(key, "tools") && strcmp(key, "nextCursor") && strcmp(key, "ttlMs") && strcmp(key, "cacheScope")) {
            json_object_object_add(result, key, json_object_get(value));
        }
    }
    for (size_t i = start; i < end; i++) {
        json_object_array_add(tools, json_object_get(json_object_array_get_idx(all, i)));
    }
    json_object_object_add(result, "tools", tools);
    json_object_object_add(result, "ttlMs", json_object_new_int(0));
    json_object_object_add(result, "cacheScope", json_object_new_string("private"));
    if (end < count) {
        json_object_object_add(result, "nextCursor", json_object_new_string(cursor));
    }
    json_object_object_add(reply, "jsonrpc", json_object_new_string("2.0"));
    json_object_object_add(reply, "id", json_object_get(id));
    json_object_object_add(reply, "result", result);
    return reply;
}

json_object *catalog_first_page(struct catalog_cursors *store, json_object *envelope, json_object *id,
                                const struct security_principal *principal, uint64_t now)
{
    json_object *body = mcp_field(envelope, "result", json_type_object);
    json_object *tools = mcp_field(body, "tools", json_type_array);
    size_t count = tools ? json_object_array_length(tools) : 0;
    if (count <= store->page_size) {
        return json_object_get(envelope);
    }
    if (!principal || count > SECURITY_PRINCIPAL_TOOLS) {
        return NULL;
    }
    struct catalog_cursor *slot = NULL;
    unsigned owned = 0;
    for (size_t i = 0; i < CURSOR_SNAPSHOTS; i++) {
        struct catalog_cursor *entry = &store->slots[i];
        if (entry->body && now >= entry->expires) {
            clear(entry);
        }
        if (entry->body) {
            owned += CRYPTO_memcmp(entry->actor, principal->actor, sizeof(entry->actor)) == 0;
        } else if (!slot) {
            slot = entry;
        }
    }
    size_t bytes;
    unsigned char nonce[16];
    if (!slot || owned >= CURSOR_PER_PRINCIPAL ||
        !json_object_to_json_string_length(body, JSON_C_TO_STRING_PLAIN, &bytes) || bytes > CURSOR_CATALOG_BYTES ||
        RAND_bytes(nonce, sizeof(nonce)) != 1 || RAND_bytes(slot->secret, sizeof(slot->secret)) != 1) {
        return NULL;
    }
    encode_hex(slot->nonce, nonce, sizeof(nonce));
    memcpy(slot->actor, principal->actor, sizeof(slot->actor));
    slot->body = json_object_get(body);
    slot->expires = now + CURSOR_LIFETIME_NS;
    json_object *first = page(store, slot, id, 0);
    if (!first) {
        clear(slot);
    }
    return first;
}

json_object *catalog_next_page(struct catalog_cursors *store, json_object *params, json_object *id,
                               const struct security_principal *principal, uint64_t now)
{
    const char *cursor = mcp_string(params, "cursor", CURSOR_HEX);
    if (!store || !principal || !cursor || strlen(cursor) != CURSOR_HEX || strspn(cursor, hex) != CURSOR_HEX) {
        return NULL;
    }
    size_t position = (size_t)(strchr(hex, cursor[CURSOR_ID_HEX]) - hex) * 16U +
                      (size_t)(strchr(hex, cursor[CURSOR_ID_HEX + 1]) - hex);
    if (!position || position % store->page_size) {
        return NULL;
    }
    for (size_t i = 0; i < CURSOR_SNAPSHOTS; i++) {
        struct catalog_cursor *slot = &store->slots[i];
        if (!slot->body) {
            continue;
        }
        if (now >= slot->expires) {
            clear(slot);
            continue;
        }
        if (!memcmp(slot->nonce, cursor, sizeof(slot->nonce)) &&
            !CRYPTO_memcmp(slot->actor, principal->actor, sizeof(slot->actor))) {
            json_object *tools = mcp_field(slot->body, "tools", json_type_array);
            char expected[CURSOR_HEX + 1];
            return position < json_object_array_length(tools) && sign_cursor(slot, position, expected) &&
                !CRYPTO_memcmp(cursor, expected, CURSOR_HEX) ? page(store, slot, id, position) : NULL;
        }
    }
    return NULL;
}
