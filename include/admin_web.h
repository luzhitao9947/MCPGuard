#ifndef MCPGUARD_ADMIN_WEB_H
#define MCPGUARD_ADMIN_WEB_H

#include <stdbool.h>
#include <event2/http.h>

struct json_object;
struct admin_web;
struct admin_web *admin_web_load(const char *root);
void admin_web_free(struct admin_web *web);
struct json_object *admin_evidence_load(const char *root);
bool admin_web_serve(const struct admin_web *web, struct evhttp_request *request);

#endif
