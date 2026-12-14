#include "security.h"

#include <math.h>
#include <string.h>

#define SCHEMA_BYTES_MAX 16384U
#define SCHEMA_NODES_MAX 256U
#define SCHEMA_STEPS_MAX 8192U
#define SCHEMA_ENUM_MAX 32U
#define SCHEMA_BRANCHES_MAX 8U
#define SCHEMA_DEPTH_MAX 24U
#define SAFE_NUMBER_MAX 9007199254740991.0

static bool field_present(json_object *object, const char *key)
{
    json_object *member = NULL;
    return json_object_object_get_ex(object, key, &member);
}

enum composition { COMPOSITION_ALL, COMPOSITION_ANY, COMPOSITION_ONE };
static const char *const compositions[] = {
    [COMPOSITION_ALL] = "allOf", [COMPOSITION_ANY] = "anyOf", [COMPOSITION_ONE] = "oneOf",
};

static bool has_composition(json_object *schema)
{
    for (size_t i = 0; i < sizeof(compositions) / sizeof(compositions[0]); i++) {
        if (field_present(schema, compositions[i])) {
            return true;
        }
    }
    return false;
}

static bool type_matches(const char *type, json_object *value)
{
    if (!strcmp(type, "object")) {
        return json_object_is_type(value, json_type_object);
    }
    if (!strcmp(type, "array")) {
        return json_object_is_type(value, json_type_array);
    }
    if (!strcmp(type, "string")) {
        return json_object_is_type(value, json_type_string);
    }
    if (!strcmp(type, "integer")) {
        return json_object_is_type(value, json_type_int);
    }
    if (!strcmp(type, "number")) {
        return json_object_is_type(value, json_type_int) || json_object_is_type(value, json_type_double);
    }
    if (!strcmp(type, "boolean")) {
        return json_object_is_type(value, json_type_boolean);
    }
    return !strcmp(type, "null") && json_object_is_type(value, json_type_null);
}

static bool finite_number(json_object *value, double *number)
{
    if (!json_object_is_type(value, json_type_int) && !json_object_is_type(value, json_type_double)) {
        return false;
    }
    *number = json_object_get_double(value);
    return isfinite(*number) && *number >= -SAFE_NUMBER_MAX && *number <= SAFE_NUMBER_MAX;
}

static int numeric_bound(const char *key)
{
    static const char *const bounds[] = {"minimum", "exclusiveMinimum", "maximum", "exclusiveMaximum"};
    for (size_t i = 0; i < sizeof(bounds) / sizeof(bounds[0]); i++) {
        if (!strcmp(key, bounds[i])) {
            return (int)i;
        }
    }
    return -1;
}

static bool primitive_literal(json_object *field)
{
    enum json_type type = json_object_get_type(field);
    double numeric;
    return type == json_type_null || type == json_type_boolean || type == json_type_string ||
        finite_number(field, &numeric);
}

static bool literal_matches(json_object *literal, json_object *value)
{
    double lhs, rhs;
    if (finite_number(literal, &lhs)) {
        return finite_number(value, &rhs) && lhs == rhs;
    }
    if (json_object_is_type(literal, json_type_string) && json_object_is_type(value, json_type_string)) {
        int size = json_object_get_string_len(literal);
        return size == json_object_get_string_len(value) &&
            !memcmp(json_object_get_string(literal), json_object_get_string(value), (size_t)size);
    }
    return json_object_equal(literal, value);
}

static bool schema_supported(json_object *schema, bool parameter_headers, bool property, unsigned depth,
                             unsigned *nodes)
{
    if (!*nodes || depth > SCHEMA_DEPTH_MAX || !json_object_is_type(schema, json_type_object)) {
        return false;
    }
    --*nodes;
    if (!json_object_object_length(schema)) {
        return true;
    }
    const char *type = mcp_string(schema, "type", 16);
    const char *types[] = {"object", "array", "string", "integer", "number", "boolean", "null"};
    bool known = false;
    for (size_t i = 0; type && i < sizeof(types) / sizeof(types[0]); i++) {
        known |= strcmp(type, types[i]) == 0;
    }
    if (!known && (field_present(schema, "type") ||
        (!field_present(schema, "enum") && !field_present(schema, "const") && !has_composition(schema)))) {
        return false;
    }
    if (!type) {
        type = "";
    }
    bool object = !strcmp(type, "object"), array = !strcmp(type, "array"), string = !strcmp(type, "string");
    bool number = !strcmp(type, "number") || !strcmp(type, "integer");
    json_object_object_foreach(schema, key, field) {
        if (!strcmp(key, "type")) {
            continue;
        }
        if (parameter_headers && property && !strcmp(key, "x-mcp-header") &&
            (!strcmp(type, "string") || !strcmp(type, "integer") || !strcmp(type, "boolean"))) {
            if (!json_object_is_type(field, json_type_string)) {
                return false;
            }
        } else if (!strcmp(key, "title") || !strcmp(key, "description")) {
            if (!json_object_is_type(field, json_type_string)) {
                return false;
            }
        } else if (!strcmp(key, "$schema")) {
            const char *dialect = mcp_string(schema, key, 80);
            if (!dialect || strcmp(dialect, "https://json-schema.org/draft/2020-12/schema")) {
                return false;
            }
        } else if (!strcmp(key, "const")) {
            if (!primitive_literal(field)) {
                return false;
            }
        } else if (!strcmp(key, "enum")) {
            if (!json_object_is_type(field, json_type_array) || !json_object_array_length(field) ||
                json_object_array_length(field) > SCHEMA_ENUM_MAX) {
                return false;
            }
            for (size_t i = 0; i < json_object_array_length(field); i++) {
                if (!primitive_literal(json_object_array_get_idx(field, i))) {
                    return false;
                }
            }
        } else if (!strcmp(key, "allOf") || !strcmp(key, "anyOf") || !strcmp(key, "oneOf")) {
            if (!json_object_is_type(field, json_type_array) || !json_object_array_length(field) ||
                json_object_array_length(field) > SCHEMA_BRANCHES_MAX) {
                return false;
            }
            for (size_t i = 0; i < json_object_array_length(field); i++) {
                if (!schema_supported(json_object_array_get_idx(field, i), false, false, depth + 1, nodes)) {
                    return false;
                }
            }
        } else if (number && numeric_bound(key) >= 0) {
            double value;
            if (!finite_number(field, &value)) {
                return false;
            }
        } else if (object && !strcmp(key, "required")) {
            if (!json_object_is_type(field, json_type_array) || json_object_array_length(field) > SCHEMA_NODES_MAX) {
                return false;
            }
            for (size_t i = 0; i < json_object_array_length(field); i++) {
                json_object *name = json_object_array_get_idx(field, i);
                if (!json_object_is_type(name, json_type_string) ||
                    strlen(json_object_get_string(name)) != (size_t)json_object_get_string_len(name)) {
                    return false;
                }
            }
        } else if (object && !strcmp(key, "properties")) {
            if (!json_object_is_type(field, json_type_object)) {
                return false;
            }
            json_object_object_foreach(field, name, child) {
                (void)name;
                if (!schema_supported(child, parameter_headers, true, depth + 1, nodes)) {
                    return false;
                }
            }
        } else if (object && !strcmp(key, "additionalProperties")) {
            if (!json_object_is_type(field, json_type_boolean)) {
                return false;
            }
        } else if (array && !strcmp(key, "items")) {
            if (!schema_supported(field, false, false, depth + 1, nodes)) {
                return false;
            }
        } else if ((string && (!strcmp(key, "maxLength") || !strcmp(key, "minLength"))) ||
                   (array && (!strcmp(key, "minItems") || !strcmp(key, "maxItems")))) {
            if (!json_object_is_type(field, json_type_int) || json_object_get_int64(field) < 0 ||
                json_object_get_int64(field) > MCP_RESPONSE_MAX) {
                return false;
            }
        } else {
            return false;
        }
    }
    return true;
}

static bool supported(json_object *schema, bool parameter_headers)
{
    size_t size = 0;
    unsigned nodes = SCHEMA_NODES_MAX;
    return json_object_is_type(schema, json_type_object) &&
        json_object_to_json_string_length(schema, JSON_C_TO_STRING_PLAIN, &size) && size <= SCHEMA_BYTES_MAX &&
        schema_supported(schema, parameter_headers, false, 0, &nodes);
}

bool security_schema_supported(json_object *schema)
{
    return supported(schema, false);
}

bool security_parameter_schema_supported(json_object *schema)
{
    return supported(schema, true);
}

struct schema_budget {
    unsigned steps;
    bool exhausted;
};

static bool spend(struct schema_budget *budget)
{
    if (!budget->steps) {
        budget->exhausted = true;
        return false;
    }
    budget->steps--;
    return true;
}

static bool literals_match(json_object *schema, json_object *value, struct schema_budget *budget)
{
    json_object *literal = NULL;
    if (json_object_object_get_ex(schema, "const", &literal) && !literal_matches(literal, value)) {
        return false;
    }
    json_object *choices = mcp_field(schema, "enum", json_type_array);
    for (size_t i = 0; choices && i < json_object_array_length(choices); i++) {
        if (!spend(budget)) {
            return false;
        }
        if (literal_matches(json_object_array_get_idx(choices, i), value)) {
            return true;
        }
    }
    return !choices;
}

static bool schema_matches(json_object *schema, json_object *value, struct schema_budget *budget);

static bool matches_compositions(json_object *schema, json_object *value, struct schema_budget *budget)
{
    for (size_t type = 0; type < sizeof(compositions) / sizeof(compositions[0]); type++) {
        json_object *branches = mcp_field(schema, compositions[type], json_type_array);
        if (!branches) {
            continue;
        }
        size_t matches = 0, count = json_object_array_length(branches);
        for (size_t i = 0; i < count; i++) {
            bool matched = schema_matches(json_object_array_get_idx(branches, i), value, budget);
            if (budget->exhausted || (type == COMPOSITION_ALL && !matched)) {
                return false;
            }
            matches += matched;
            if (type == COMPOSITION_ANY && matched) {
                break;
            }
            if (type == COMPOSITION_ONE && matches > 1) {
                return false;
            }
        }
        if ((type == COMPOSITION_ANY && !matches) || (type == COMPOSITION_ONE && matches != 1)) {
            return false;
        }
    }
    return true;
}

static bool schema_matches(json_object *schema, json_object *value, struct schema_budget *budget)
{
    if (!spend(budget)) {
        return false;
    }
    if (!json_object_object_length(schema)) {
        return true;
    }
    const char *type = mcp_string(schema, "type", 16);
    if ((type && !type_matches(type, value)) || !literals_match(schema, value, budget) ||
        !matches_compositions(schema, value, budget)) {
        return false;
    }
    if (!type) {
        return has_composition(schema) || field_present(schema, "const") || field_present(schema, "enum");
    }
    if (json_object_is_type(value, json_type_object)) {
        json_object *properties = mcp_field(schema, "properties", json_type_object);
        json_object *required = mcp_field(schema, "required", json_type_array);
        json_object *additional = mcp_field(schema, "additionalProperties", json_type_boolean);
        for (size_t i = 0; required && i < json_object_array_length(required); i++) {
            if (!spend(budget) || !field_present(value, json_object_get_string(json_object_array_get_idx(required, i)))) {
                return false;
            }
        }
        json_object_object_foreach(value, key, child) {
            json_object *expected = mcp_field(properties, key, json_type_object);
            if ((expected ? !schema_matches(expected, child, budget) : !spend(budget)) ||
                (!expected && additional && !json_object_get_boolean(additional))) {
                return false;
            }
        }
    } else if (json_object_is_type(value, json_type_array)) {
        size_t length = json_object_array_length(value);
        json_object *minimum = mcp_field(schema, "minItems", json_type_int);
        json_object *maximum = mcp_field(schema, "maxItems", json_type_int);
        if ((minimum && length < (uint64_t)json_object_get_int64(minimum)) ||
            (maximum && length > (uint64_t)json_object_get_int64(maximum))) {
            return false;
        }
        json_object *items = mcp_field(schema, "items", json_type_object);
        for (size_t i = 0; items && i < length; i++) {
            if (!schema_matches(items, json_object_array_get_idx(value, i), budget)) {
                return false;
            }
        }
    } else if (json_object_is_type(value, json_type_string)) {
        const unsigned char *bytes = (const unsigned char *)json_object_get_string(value);
        size_t length = (size_t)json_object_get_string_len(value);
        int64_t characters = 0;
        for (size_t i = 0; i < length; i++) {
            characters += (bytes[i] & 0xc0) != 0x80;
        }
        json_object *minimum = mcp_field(schema, "minLength", json_type_int);
        json_object *maximum = mcp_field(schema, "maxLength", json_type_int);
        if ((minimum && characters < json_object_get_int64(minimum)) ||
            (maximum && characters > json_object_get_int64(maximum))) {
            return false;
        }
    } else if (json_object_is_type(value, json_type_int) || json_object_is_type(value, json_type_double)) {
        json_object_object_foreach(schema, key, field) {
            int bound = numeric_bound(key);
            double number, edge;
            if (bound >= 0 && (!finite_number(value, &number) || !finite_number(field, &edge) ||
                (bound == 0 && number < edge) || (bound == 1 && number <= edge) ||
                (bound == 2 && number > edge) || (bound == 3 && number >= edge))) {
                return false;
            }
        }
    }
    return true;
}

bool security_schema_matches(json_object *schema, json_object *value)
{
    struct schema_budget budget = {.steps = SCHEMA_STEPS_MAX};
    return schema_matches(schema, value, &budget) && !budget.exhausted;
}

bool security_output_valid(json_object *message, json_object *definition)
{
    json_object *result = mcp_field(message, "result", json_type_object);
    if (!result) {
        return mcp_field(message, "error", json_type_object) != NULL;
    }
    json_object *content = mcp_field(result, "content", json_type_array);
    json_object *structured = mcp_field(result, "structuredContent", json_type_object);
    json_object *schema = mcp_field(definition, "outputSchema", json_type_object);
    if (!content || (field_present(result, "structuredContent") && !structured) ||
        (field_present(result, "isError") && !mcp_field(result, "isError", json_type_boolean)) ||
        (schema && !json_object_get_boolean(mcp_field(result, "isError", json_type_boolean)) &&
         (!structured || !security_schema_matches(schema, structured)))) {
        return false;
    }
    for (size_t i = 0; i < json_object_array_length(content); i++) {
        json_object *block = json_object_array_get_idx(content, i);
        const char *type = mcp_string(block, "type", 16);
        if (!type || strcmp(type, "text") || !mcp_field(block, "text", json_type_string)) {
            return false;
        }
    }
    return true;
}

void security_mark_untrusted(json_object *value, const char *source)
{
    json_object *meta = json_object_new_object();
    json_object_object_add(meta, "io.mcpguard/source", json_object_new_string(source));
    json_object_object_add(meta, "io.mcpguard/contentTrust", json_object_new_string("untrusted"));
    json_object_object_add(value, "_meta", meta);
}
