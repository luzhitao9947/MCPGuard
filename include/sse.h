#ifndef MCPGUARD_SSE_H
#define MCPGUARD_SSE_H

#include <stdbool.h>
#include <stddef.h>
#include <event2/buffer.h>

struct sse_parser {
    struct evbuffer *line;
    struct evbuffer *data;
    bool after_cr;
    bool has_data;
};

typedef bool (*sse_handler)(void *, const unsigned char *, size_t);
bool sse_feed(struct sse_parser *parser, const unsigned char *bytes, size_t length,
              sse_handler handler, void *context);

#endif
