#ifndef MCPGUARD_HTTP_INPUT_H
#define MCPGUARD_HTTP_INPUT_H

#include <stdbool.h>
#include <stddef.h>

struct evkeyvalq;
bool http_input_valid(const struct evkeyvalq *headers, size_t body_bytes, size_t body_limit);

#endif
