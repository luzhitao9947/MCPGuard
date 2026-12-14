#ifndef MCPGUARD_TRACE_SINK_H
#define MCPGUARD_TRACE_SINK_H

#include "trace.h"

uint64_t telemetry_group_start(struct telemetry *sink);
void telemetry_record(struct telemetry *sink, json_object *attributes, const struct trace *trace,
                      const char *name, int kind, bool failed, bool critical, uint64_t duration_ns);

#endif
