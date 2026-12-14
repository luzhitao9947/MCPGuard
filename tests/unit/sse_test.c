#include "sse.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

struct events {
    unsigned count;
    char payload[80];
};

static bool record(void *context, const unsigned char *data, size_t length)
{
    struct events *events = context;
    if (!data || length >= sizeof(events->payload)) {
        return false;
    }
    memcpy(events->payload, data, length);
    events->payload[length] = '\0';
    events->count++;
    return true;
}

static bool fragments(struct sse_parser *parser, struct events *events)
{
    const unsigned char wire[] = ": ignored\r\ndata: {\r\ndata: \"text\":\"\xe9\x97\xb8\"}\r\n\r\n";
    for (size_t i = 0; i < sizeof(wire) - 1; i++) {
        if (!sse_feed(parser, wire + i, 1, record, events)) {
            return false;
        }
    }
    const unsigned char partial[] = "data: unfinished\n";
    return sse_feed(parser, partial, sizeof(partial) - 1, record, events) &&
           events->count == 1 && strcmp(events->payload, "{\n\"text\":\"\xe9\x97\xb8\"}") == 0;
}

static bool bounds(struct sse_parser *parser, struct events *events)
{
    unsigned char bytes[32769];
    memset(bytes, 'a', sizeof(bytes));
    if (sse_feed(parser, bytes, sizeof(bytes), record, events)) {
        return false;
    }
    memcpy(bytes, "data: ", 6);
    bytes[20000] = '\n';
    return sse_feed(parser, bytes, 20001, record, events) &&
           !sse_feed(parser, bytes, 20001, record, events) &&
           events->count == 1;
}

int main(void)
{
    struct sse_parser parser = {.line = evbuffer_new(), .data = evbuffer_new()};
    struct events events = {0};
    if (!parser.line || !parser.data) {
        return EXIT_FAILURE;
    }
    bool ok = fragments(&parser, &events);
    evbuffer_drain(parser.line, evbuffer_get_length(parser.line));
    evbuffer_drain(parser.data, evbuffer_get_length(parser.data));
    parser.has_data = false;
    ok = ok && bounds(&parser, &events);
    evbuffer_free(parser.line);
    evbuffer_free(parser.data);
    if (!ok) {
        fputs("SSE framing or bounds check failed\n", stderr);
    }
    return ok ? EXIT_SUCCESS : EXIT_FAILURE;
}
