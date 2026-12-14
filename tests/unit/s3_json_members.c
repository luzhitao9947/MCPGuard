#include "protocol.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

struct fixture {
    const char *wire;
    bool valid;
};

int main(int argc, char **argv)
{
    if (argc == 2) {
        json_object *value = mcp_parse(argv[1], strlen(argv[1]));
        bool valid = value != NULL;
        json_object_put(value);
        return valid ? 0 : 2;
    }
    const struct fixture fixtures[] = {
        {"{\"label\":\"a\",\"label\":\"b\"}", false},
        {"{\"label\":1,\"l\\u0061bel\":2}", false},
        {"{\"outer\":[{\"entry\":true,\"entry\":false}]}", false},
        {"{\"outer\":{\"group\":{},\"group\":{\"nested\":0}}}", false},
        {"{\"key\\u0000extra\" \t :0}", false},
        {"{\"key\":\"value\\u0000extra\"}", true},
        {"{\"key\\\\u0000\":1,\"key\":2}", true},
        {"{\"key:\\\"\":\"literal: colon\\\\\",\"other\":[{\"inner\":true}]}", true},
        {"[{\"label\":1},{\"label\":2}]", true},
        {"{\"left\":{\"id\":1},\"right\":{\"id\":2}}", true},
        {"{}", true},
        {"{\"display\":\"unterminated}", false},
        {"{\"x\":1} {\"y\":2}", false},
        {"{\"value\":18446744073709551615}", true},
        {"{\"value\":18446744073709551616}", false},
        {"{\"value\":-9223372036854775808}", true},
        {"{\"value\":-9223372036854775809}", false},
        {"{\"value\":1e309}", false},
        {"{\"value\":9.3e307,\"integer_spelling\":\"18446744073709551616\"}", true},
        {"{\"value\":-2.5e-3}", true},
    };
    for (size_t i = 0; i < sizeof(fixtures) / sizeof(fixtures[0]); i++) {
        json_object *value = mcp_parse(fixtures[i].wire, strlen(fixtures[i].wire));
        bool valid = value != NULL;
        json_object_put(value);
        if (valid != fixtures[i].valid) {
            fprintf(stderr, "Unexpected parser result for fixture %zu: %s\n", i, fixtures[i].wire);
            return 1;
        }
    }
    const size_t count = 65536;
    char *array = malloc(2 * count + 1);
    if (!array) {
        return 1;
    }
    array[0] = '[';
    for (size_t i = 0; i < count; i++) {
        array[1 + 2 * i] = '0';
        array[2 + 2 * i] = i + 1 == count ? ']' : ',';
    }
    json_object *over_budget = mcp_parse(array, 2 * count + 1);
    bool rejected = over_budget == NULL;
    json_object_put(over_budget);
    array[2 * count - 2] = ']';
    json_object *at_budget = mcp_parse(array, 2 * count - 1);
    bool accepted = at_budget != NULL;
    json_object_put(at_budget);
    free(array);
    if (!rejected || !accepted) {
        fputs("JSON node budget failed\n", stderr);
        return 1;
    }
    puts("20 member and numeric cases plus two node-budget boundaries passed");
    return 0;
}
