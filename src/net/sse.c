#include "sse.h"

#include <string.h>

#define SSE_EVENT_MAX (32U * 1024U)

static bool finish_line(struct sse_parser *parser, sse_handler handler, void *context)
{
    size_t length = evbuffer_get_length(parser->line);
    if (length == 0) {
        if (!parser->has_data) {
            return true;
        }
        size_t data_length = evbuffer_get_length(parser->data);
        const unsigned char *data = evbuffer_pullup(parser->data, -1);
        bool ok = handler(context, data, data_length);
        evbuffer_drain(parser->data, data_length);
        parser->has_data = false;
        return ok;
    }
    const unsigned char *line = evbuffer_pullup(parser->line, -1);
    if (!line) {
        return false;
    }
    if ((length == 4 && memcmp(line, "data", 4) == 0) ||
        (length >= 5 && memcmp(line, "data:", 5) == 0)) {
        size_t offset = length == 4 ? 4 : 5;
        if (offset < length && line[offset] == ' ') {
            offset++;
        }
        size_t previous = evbuffer_get_length(parser->data);
        size_t extra = length - offset + (parser->has_data ? 1U : 0U);
        if (extra > SSE_EVENT_MAX - previous ||
            (parser->has_data && evbuffer_add(parser->data, "\n", 1) != 0) ||
            evbuffer_add(parser->data, line + offset, length - offset) != 0) {
            return false;
        }
        parser->has_data = true;
    }
    evbuffer_drain(parser->line, length);
    return true;
}

bool sse_feed(struct sse_parser *parser, const unsigned char *bytes, size_t length,
              sse_handler handler, void *context)
{
    while (length > 0) {
        if (parser->after_cr) {
            parser->after_cr = false;
            if (*bytes == '\n') {
                bytes++;
                length--;
                continue;
            }
        }
        size_t fragment = 0;
        while (fragment < length && bytes[fragment] != '\r' && bytes[fragment] != '\n') {
            fragment++;
        }
        if (fragment > SSE_EVENT_MAX - evbuffer_get_length(parser->line) ||
            evbuffer_add(parser->line, bytes, fragment) != 0) {
            return false;
        }
        bytes += fragment;
        length -= fragment;
        if (length > 0) {
            parser->after_cr = *bytes == '\r';
            if (!finish_line(parser, handler, context)) {
                return false;
            }
            bytes++;
            length--;
        }
    }
    return true;
}
