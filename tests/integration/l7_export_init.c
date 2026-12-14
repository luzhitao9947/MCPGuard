#define _GNU_SOURCE
#include <curl/curl.h>
#include <errno.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

/* Linked only to the local test executable. The fixture uses security off and no reload. */
CURL *__real_curl_easy_init(void);
int __real_pthread_create(pthread_t *, const pthread_attr_t *, void *(*)(void *), void *);

CURL *__wrap_curl_easy_init(void)
{
    static atomic_uint calls;
    const char *mode = getenv("MCPGUARD_TEST_INIT");
    if (mode && gettid() != getpid()) {
        unsigned attempt = atomic_fetch_add(&calls, 1);
        if (!strcmp(mode, "offline") || (!strcmp(mode, "transient") && attempt < 2)) {
            return NULL;
        }
    }
    return __real_curl_easy_init();
}

int __wrap_pthread_create(pthread_t *thread, const pthread_attr_t *attr, void *(*start)(void *), void *context)
{
    const char *mode = getenv("MCPGUARD_TEST_INIT");
    if (mode && ((!strcmp(mode, "exporter") && gettid() != getpid()) ||
                 (!strcmp(mode, "worker") && gettid() == getpid()))) {
        return EAGAIN;
    }
    return __real_pthread_create(thread, attr, start, context);
}
