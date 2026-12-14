"""Turn applied workflow-addressed HTTP fault spans into bounded replay rules."""
import argparse
import json
from pathlib import Path
import re


FIELDS = {"experimentId": "fault.experiment_id", "logicalTaskId": "fault.logical_task_id",
          "logicalOperationId": "fault.logical_operation_id", "workflowStepId": "fault.workflow_step_id",
          "attemptId": "fault.attempt_id"}
POINTS = {"pre_request", "post_response", "upstream_connect", "response_headers"}


def plan(rows):
    rules = {}
    seeds = set()
    for row in rows:
        if row.get("event") != "mcp.fault.evaluate":
            continue
        attributes = row.get("attributes", {})
        point = attributes.get("fault.injection_point")
        if attributes.get("fault.outcome") != "applied" or attributes.get("fault.type") != 2 or \
                point not in POINTS or not all(field in attributes for field in FIELDS.values()):
            continue
        keys = {name: attributes[field] for name, field in FIELDS.items()}
        if any(not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", value)
               for value in keys.values()):
            raise ValueError("Invalid workflow key in audit")
        tool = attributes.get("mcp.tool.name")
        direction = attributes.get("fault.selection_direction")
        value = attributes.get("fault.value")
        seed = attributes.get("fault.seed")
        if not isinstance(tool, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", tool) or \
                direction not in ("request", "response") or value not in (500, 502, 503) or \
                type(seed) is not int or not 0 <= seed < 2**63:
            raise ValueError("Invalid scoped HTTP fault in audit")
        if point != "post_response" and direction != "request":
            raise ValueError("Transport points require request selection")
        seeds.add(seed)
        rule = {"direction": direction, "tool": tool, "action": "http", "value": value,
                "selectionKey": "workflow", "workflowMatch": keys}
        if point != "post_response":
            rule["injectionPoint"] = point
        key = (tool, *keys.values())
        if key in rules and rules[key] != rule:
            raise ValueError("Conflicting observed effects for one workflow attempt")
        rules[key] = rule
    if not 0 < len(rules) <= 32 or len(seeds) != 1:
        raise ValueError("Expected 1–32 compatible HTTP fault rules from one seed")
    return {"seed": next(iter(seeds)), "rules": [{"id": f"replay_{index}", **rule}
              for index, (_, rule) in enumerate(sorted(rules.items()), 1)]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("audit", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    with args.audit.open(encoding="utf-8") as audit:
        replay = plan(json.loads(line) for line in audit if line.strip())
    with args.output.open("x", encoding="utf-8") as destination:
        json.dump(replay, destination, separators=(",", ":"))
    print(f"Recorded {len(replay['rules'])} applied decisions")


if __name__ == "__main__":
    main()
