"""Project O7 observations from a trusted gateway export onto the actual decision site."""
from collections import defaultdict
from copy import deepcopy
import json
import sys

from tools.o7_spool import candidates, collector_rows


def decision_sites(rows):
    grouped = defaultdict(set)
    for row in rows:
        attrs = row["attributes"]
        grouped[row["trace_id"], row["span_id"]].add((
            row["event"], row.get("parent_span_id"), attrs.get("mcp.upstream.name"),
            attrs.get("mcp.security.decision"), row["failed"]))
    original = candidates(rows)
    projected = deepcopy(original)
    for request in projected:
        trace, owner = request["trace_id"], request["request_span"]
        roots = grouped.get((trace, owner), set())
        for item in request["candidates"]:
            if item.get("phase") != "authorization":
                continue
            evidence = grouped[trace, item["supporting_span"]]
            if (len(roots) != 1 or next(iter(roots))[0] != "mcp.gateway.receive" or
                    len(evidence) != 1):
                item["evidence"] = "possible"
                request["observation_gaps"].append("unverified_decision_owner")
                continue
            event, parent, target, decision, failed = next(iter(evidence))
            if event != "mcp.security.inspect" or parent != owner or not failed or decision != "DENY":
                raise ValueError("Inconsistent gateway decision")
            item.update(server="gateway", target_server=target, decision_event=event)
        observed = sum(item["evidence"] == "observed" for item in request["candidates"])
        if request["status"] != "HEALTHY":
            request["status"] = "COMPOUND" if observed > 1 else "LOCATED" if observed else "ABSTAIN"
    return {"o7": original, "decision_sites": projected}


if __name__ == "__main__":
    print(json.dumps(decision_sites(list(collector_rows(json.load(sys.stdin))))))
