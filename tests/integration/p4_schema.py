"""Compare new bounded C JSON Schema checks with an independent Draft 2020-12 validator."""
from copy import deepcopy
import json
from pathlib import Path
import sys
import tempfile

from m1 import documents_server, gateway_process
from m4 import env_for
from u3_multitool import approval
from u3_registry import TOKEN, entry, pins, publish
from agents.deterministic import exchange, message
from servers.documents import DocumentsHandler

SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["mode", "seq", "samples", "selected"],
    "properties": {
        "mode": {"enum": ["observe", "audit"]},
        "seq": {"allOf": [{"type": "integer", "minimum": 1}, {"type": "integer", "maximum": 10}]},
        "selected": {"type": "number", "enum": [0.5, 1]},
        "bulk": {"type": "array", "items": {"type": "integer"}},
        "samples": {"type": "array", "minItems": 1, "maxItems": 3, "items": {
            "type": "object", "required": ["label", "score", "fixed"], "additionalProperties": False,
            "properties": {"label": {"type": "string", "minLength": 1, "maxLength": 3},
                           "score": {"type": "number", "exclusiveMinimum": -0.5, "maximum": 1.5},
                           "fixed": {"const": None}},
        }},
    },
}


class SchemaPeer(DocumentsHandler):
    schema = SCHEMA
    business = []

    def dispatch(self, request):
        if request["method"] == "tools/list":
            self.reply(request["id"], result={"tools": [{"name": "search", "inputSchema": self.schema}]})
        else:
            self.business.append(request["id"])
            self.reply(request["id"], result={"content": []})


def cases():
    for size in (0, 1, 2, 3, 4):
        for score in (-0.5, -0.25, 1.5, 1.75):
            args = {"mode": "observe", "seq": 10, "selected": 1.0,
                    "samples": [{"label": "界😀", "score": score, "fixed": None}] * size}
            yield args, 1 <= size <= 3 and -0.5 < score <= 1.5
    base = {"mode": "audit", "seq": 1, "selected": 0.5, "samples": [{"label": "x", "score": 0, "fixed": None}]}
    for key, replacement in (("mode", "audit\x00"), ("mode", True), ("seq", 0), ("seq", 11), ("seq", True),
                             ("selected", 0.6), ("extra", 1)):
        yield {**base, key: replacement}, False
    for key in base:
        yield {name: value for name, value in base.items() if name != key}, False
    for key, replacement in (("label", ""), ("label", "甲乙丙丁"), ("fixed", False), ("score", "-0.25"), ("extra", 1)):
        yield {**base, "samples": [{**base["samples"][0], key: replacement}]}, False
    yield {**base, "bulk": list(range(64))}, True


def verify(binary, directory, upstream, reference):
    routes, policy, database = (directory / name for name in ("routes.json", "policy.json", "pins.sqlite"))
    policy.write_text('{"rules":[]}', encoding="utf-8")
    publish(routes, entry("docs", upstream))
    env = {**env_for("", "off"), "MCPGUARD_ROUTE_CONFIG": str(routes), "MCPGUARD_BASELINES": str(database),
           "MCPGUARD_SECURITY": "full", "MCPGUARD_TOKEN": TOKEN, "MCPGUARD_POLICY": str(policy)}
    name, auth = "docs__search", {"Authorization": "Bearer " + TOKEN}

    with gateway_process(binary, env=env) as port:
        def catalog():
            status, body = exchange(port, message("tools/list", "catalog"), auth)
            assert status == 200
            return body["result"]["tools"]

        def call(identity, args):
            return exchange(port, message("tools/call", identity, name=name, arguments=args), auth)

        assert not catalog()
        approval(binary, database, name, pins(database, "@registry/" + name, 0)[1])
        assert catalog()[0]["inputSchema"] == SCHEMA
        accepted, tested = [], 0
        for tested, (arguments, expected) in enumerate(cases(), 1):
            if reference is not None:
                assert reference.is_valid(arguments) == expected
            identity = f"case-{tested}"
            status, response = call(identity, arguments)
            assert status == (200 if expected else 403), (identity, status, response, arguments)
            if expected:
                accepted.append(identity)
        budget_case = {"mode": "audit", "seq": 1, "selected": 0.5,
                       "samples": [{"label": "x", "score": 0, "fixed": None}], "bulk": [0] * 8200}
        assert call("step-limit", budget_case)[0] == 403
        for unsupported in ({"$ref": "https://schema.example.invalid/object"},
                            {"enum": [{"nested": True}]}, {"type": "string", "pattern": "x"},
                            {"type": "object", "properties": {str(i): {} for i in range(260)}},
                            {"type": "string", "enum": [str(i) for i in range(33)]},
                            {"allOf": [{}] * 9}):
            SchemaPeer.schema = deepcopy(SCHEMA)
            SchemaPeer.schema["properties"]["mode"] = unsupported
            assert not catalog()
        assert SchemaPeer.business == accepted
    return {"differential_cases": tested if reference else 0, "wire_cases": tested,
            "business_dispatched": len(accepted), "resource_budget_rejection": True,
            "unsupported_definitions": 6}


if __name__ == "__main__":
    validator = None
    if "--reference" in sys.argv[2:]:
        from jsonschema import Draft202012Validator
        Draft202012Validator.check_schema(SCHEMA)
        validator = Draft202012Validator(SCHEMA)
    with tempfile.TemporaryDirectory(prefix="mcpguard-p4-") as tmp, documents_server(SchemaPeer) as upstream:
        print(json.dumps(verify(sys.argv[1], Path(tmp), upstream, validator)))
