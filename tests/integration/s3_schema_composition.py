"""Validate bounded Schema composition through a real approved tool."""
import argparse
from copy import deepcopy
import json
from pathlib import Path
import tempfile

from m1 import documents_server, gateway_process
from m4 import env_for
from p4_schema import SchemaPeer
from agents.deterministic import exchange, message
from tools.v2_stream_experiment import digest, tree_hash
from u3_multitool import approval
from u3_registry import TOKEN, entry, pins, publish


SCHEMA = {"type": "object", "required": ["selector", "band"], "additionalProperties": False, "properties": {
    "selector": {"anyOf": [{"type": "string", "minLength": 2}, {"type": "integer", "minimum": 0}]},
    "band": {"oneOf": [{"type": "integer", "minimum": 0}, {"type": "integer", "maximum": 10}]},
    "budget": {"oneOf": [{}, {"type": "array", "items": {"type": "integer"}}]},
}}


def verify(binary, directory, upstream, reference):
    routes, policy, database = (directory / name for name in ("routes.json", "policy.json", "pins.sqlite"))
    policy.write_text('{"rules":[]}', encoding="utf-8")
    publish(routes, entry("docs", upstream))
    env = {**env_for("", "off"), "MCPGUARD_ROUTE_CONFIG": str(routes), "MCPGUARD_BASELINES": str(database),
           "MCPGUARD_SECURITY": "full", "MCPGUARD_TOKEN": TOKEN, "MCPGUARD_POLICY": str(policy)}
    name, auth = "docs__search", {"Authorization": "Bearer " + TOKEN}
    cases = []
    with gateway_process(str(binary), env=env) as port:
        def catalog():
            status, body = exchange(port, message("tools/list", "catalog"), auth)
            assert status == 200
            return body["result"]["tools"]

        def call(identity, arguments):
            return exchange(port, message("tools/call", identity, name=name, arguments=arguments), auth)

        assert not catalog()
        approval(str(binary), database, name, pins(database, "@registry/" + name, 0)[1])
        assert catalog()[0]["inputSchema"] == SCHEMA
        accepted = []
        for selector in ("x", "测试", 0, -1, 12, True, None):
            for band in (-2, 0, 10, 11, "11", False, None):
                instance = {"selector": selector, "band": band}
                expected = ((type(selector) is str and len(selector) >= 2) or
                            (type(selector) is int and selector >= 0)) and type(band) is int and (band < 0 or band > 10)
                if reference:
                    assert reference.is_valid(instance) == expected
                identity = f"case-{len(cases)}"
                status, body = call(identity, instance)
                assert status == (200 if expected else 403), (instance, status, body)
                cases.append({"arguments": instance, "expected": expected, "status": status})
                if expected:
                    accepted.append(identity)
        # The first branch accepts trivially. The expensive branch may also match, so exhaustion cannot imply uniqueness.
        assert call("exhausted-one-of", {"selector": 0, "band": -1, "budget": [0] * 8200})[0] == 403
        for bad in ({"anyOf": [{}] * 9}, {"oneOf": []}, {"oneOf": {"type": "string"}},
                    {"anyOf": [{"type": "string", "x-mcp-header": "InvalidUnderComposition"}]}):
            SchemaPeer.schema = deepcopy(SCHEMA)
            SchemaPeer.schema["properties"]["selector"] = bad
            assert not catalog()
        assert SchemaPeer.business == accepted
    return {"cases": cases, "wire_cases": len(cases), "reference_cases": len(cases) if reference else 0,
            "business_calls": len(accepted), "budget_exhaustion_rejected": True, "unsupported_definitions_rejected": 4}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("--reference", action="store_true")
    cli.add_argument("--output", type=Path)
    args = cli.parse_args()
    validator = None
    if args.reference:
        from jsonschema import Draft202012Validator
        Draft202012Validator.check_schema(SCHEMA)
        validator = Draft202012Validator(SCHEMA)
    SchemaPeer.schema = SCHEMA
    with (tempfile.TemporaryDirectory(prefix="mcpguard-s3-schema-") as directory,
          documents_server(SchemaPeer) as upstream):
        binary = args.gateway.resolve(strict=True)
        report = verify(binary, Path(directory), upstream, validator)
    if args.output:
        args.output.mkdir()
        path = args.output / "report.json"
        path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        (args.output / "manifest.json").write_text(json.dumps({"gateway_sha256": digest(binary),
            "source_tree_sha256": tree_hash(), "runner_sha256": digest(Path(__file__)),
            "sha256": {path.name: digest(path)}}, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({key: val for key, val in report.items() if key != "cases"}))
