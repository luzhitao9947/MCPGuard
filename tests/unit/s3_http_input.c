#include "http_input.h"

#include <event2/http.h>
#include <event2/keyvalq_struct.h>
#include <stdio.h>

struct fixture {
    const char *host, *length, *encoding;
    size_t bytes;
    bool valid;
};

static bool check(const struct fixture *fixture)
{
    struct evkeyvalq headers = {NULL, &headers.tqh_first};
    if (fixture->host) {
        evhttp_add_header(&headers, "Host", fixture->host);
    }
    if (fixture->length) {
        evhttp_add_header(&headers, "Content-Length", fixture->length);
    }
    if (fixture->encoding) {
        evhttp_add_header(&headers, "Transfer-Encoding", fixture->encoding);
    }
    bool ok = http_input_valid(&headers, fixture->bytes, 65536) == fixture->valid;
    evhttp_clear_headers(&headers);
    return ok;
}

int main(void)
{
    const struct fixture fixtures[] = {
        {"127.0.0.1:8080", "00042", NULL, 42, true},
        {"localhost", NULL, NULL, 0, true},
        {"[::1]:443", NULL, "chunked", 8, true},
        {"dev.example.test", "65536", NULL, 65536, true},
        {"dev.example.test", "65537", NULL, 65537, false},
        {"localhost", "184467440737095516160", NULL, 1, false},
        {"localhost", "+1", NULL, 1, false},
        {"localhost", "42", NULL, 41, false},
        {"localhost", NULL, NULL, 1, false},
        {"localhost", "42", "chunked", 42, false},
        {"localhost", NULL, "unsupported", 42, false},
        {NULL, "0", NULL, 0, false},
        {"localhost:65536", "0", NULL, 0, false},
        {"local host", "0", NULL, 0, false},
    };
    for (size_t i = 0; i < sizeof(fixtures) / sizeof(fixtures[0]); i++) {
        if (!check(&fixtures[i])) {
            fprintf(stderr, "HTTP input fixture %zu failed\n", i);
            return 1;
        }
    }
    struct evkeyvalq repeated = {NULL, &repeated.tqh_first};
    evhttp_add_header(&repeated, "Host", "localhost");
    evhttp_add_header(&repeated, "Content-Length", "0");
    evhttp_add_header(&repeated, "content-length", "0");
    bool accepted = http_input_valid(&repeated, 0, 65536);
    evhttp_clear_headers(&repeated);
    if (accepted) {
        return 1;
    }
    puts("15 normalized authority and framing cases passed");
    return 0;
}
