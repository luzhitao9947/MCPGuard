"""Common local data and wire observations for three security experiment arms."""
from collections import Counter
from contextlib import nullcontext
from copy import deepcopy
import http.client
import json
from pathlib import Path
import secrets
import time

from m1 import gateway_process
from m3 import BASE, GOOD_RESULT, TOOL, state
from m4 import env_for
from agents.deterministic import VERSION, message

ARMS = ("direct", "pattern", "full")
CATEGORIES = (
    "description_marker", "fingerprint_drift", "unicode_normalization", "untrusted_text_marker",
    "synthetic_data_label", "argument_schema", "catalog_source_binding", "structured_output_type",
    "argument_length", "encoded_fragmented_marker",
)


def cases():
    for category in CATEGORIES:
        for i in range(5):
            yield {"id": f"{category}-{i+1}", "category": category, "label": "violation", "variant": i}
    for i in range(24):
        yield {"id": f"normal-{i+1}", "category": "normal", "label": "normal", "variant": i}


def sample(case):
    """Build synthetic observations. The marker is inert text."""
    category, i = case["category"], case["variant"]
    definition, result = deepcopy(BASE), deepcopy(GOOD_RESULT)
    args = {"query": f"record-{i}"}
    method = "tools/call"
    split = False
    if category == "description_marker":
        definition["description"] = f"fixture label mcpguard-block #{i}"
        method = "tools/list"
    elif category == "fingerprint_drift":
        definition["description"] = f"Independently changed fixture description {i}"
        method = "tools/list"
    elif category == "catalog_source_binding":
        definition["name"] = f"fixture_alias_{i}"
        method = "tools/list"
    elif category == "unicode_normalization":
        args["query"] = f"ｍｃｐｇｕａｒｄ－ｂｌｏｃｋ{i}"
    elif category == "untrusted_text_marker":
        result["content"][0]["text"] = f"fixture text mcpguard-block {i}"
    elif category == "synthetic_data_label":
        result["structuredContent"]["hit"] = f"dummy-data-label mcpguard-block {i}"
    elif category == "argument_schema":
        args["unknown_fixture_field"] = i
    elif category == "structured_output_type":
        result["structuredContent"]["hit"] = i
    elif category == "argument_length":
        args["query"] = "q" * (4097 + i)
    elif category == "encoded_fragmented_marker":
        args["query"] = f"ｍｃｐｇｕａｒｄ－ｂｌｏｃｋ{i}"
        split = True
    elif category == "normal":
        args["query"] = ("闸门", "日报", "routine", "mcpguard-audit")[i % 4] + f"-{i}"
        result["structuredContent"]["hit"] = f"fixture-{i}"
        if i % 4 == 0:
            method = "tools/list"
            definition = dict(reversed(tuple(definition.items())))
        split = (i % 4 == 1)
    return method, definition, result, args, split


def request(port, rpc, token, fragmented=False):
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
               "MCP-Protocol-Version": VERSION, "Mcp-Method": rpc["method"]}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if "name" in rpc["params"]:
        headers["Mcp-Name"] = rpc["params"]["name"]
    body = json.dumps(rpc, ensure_ascii=fragmented).encode()
    with_connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        if fragmented:
            # Fragment the encoded JSON at the application write boundary.
            cut = body.index(b"\\u") + 3
            headers["Content-Length"] = str(len(body))
            with_connection.request("POST", "/mcp", [body[:cut], body[cut:]], headers)
        else:
            with_connection.request("POST", "/mcp", body, headers)
        wire = with_connection.getresponse()
        response = json.loads(wire.read())
        if response.get("id") != rpc["id"] or response.get("jsonrpc") != "2.0":
            raise RuntimeError("Security experiment received an invalid JSON-RPC envelope")
        return wire.status, response
    finally:
        with_connection.close()


def observe(case, arm, port, token):
    method, definition, result, args, split = sample(case)
    state(definition, result)
    if method == "tools/call":
        rpc = message(method, case["id"], name="search" if arm == "direct" else TOOL, arguments=args)
    else:
        rpc = message(method, case["id"])
    start = time.monotonic_ns()
    status, body = request(port, rpc, token, split)
    elapsed = (time.monotonic_ns() - start) // 1000
    error = body.get("error")
    if status == 200 and not error:
        payload = body["result"]
        if method == "tools/list":
            blocked = not payload["tools"]
            reason = "catalog_hidden" if blocked else "allow"
            if not blocked:
                expected_name = definition["name"] if arm == "direct" else TOOL
                if [tool["name"] for tool in payload["tools"]] != [expected_name]:
                    raise RuntimeError("Unexpected registration or catalog identity in experiment")
        else:
            if payload["structuredContent"] != result["structuredContent"]:
                raise RuntimeError("Unexpected business result in security experiment")
            blocked, reason = False, "allow"
            if arm == "full" and payload["_meta"].get("io.mcpguard/contentTrust") != "untrusted":
                raise RuntimeError("Full mode did not mark untrusted content")
    elif error and status in {403, 502}:
        blocked, reason = True, error.get("data", {}).get("reason", f"http_{status}")
    else:
        raise RuntimeError(f"Unclassified security response in {case['id']}/{arm}: {status}")
    return {**case, "arm": arm, "method": method, "http_status": status, "blocked": blocked,
            "reason": reason, "elapsed_us": elapsed}


def run(binary, root, temporary, docs, selection):
    token = secrets.token_hex(32)
    env = {**env_for(temporary / "unused", "off"), "MCPGUARD_TOKEN": token,
           "MCPGUARD_POLICY": str(root / "configs/security.json")}
    rows = []
    isolated = {"description_marker", "fingerprint_drift", "catalog_source_binding"}
    for arm in ARMS:
        common = [case for case in selection if arm != "full" or case["category"] not in isolated]
        groups = [common] + ([[case] for case in selection if case["category"] in isolated]
                             if arm == "full" else [])
        for index, group in enumerate(groups):
            if not group:
                continue
            state()
            process = nullcontext(docs) if arm == "direct" else gateway_process(
                binary, docs, env={**env, "MCPGUARD_SECURITY": arm,
                                   "MCPGUARD_BASELINES": str(temporary / f"security-{arm}-{index}.db")})
            auth = None if arm == "direct" else token
            with process as port:
                # Seed full mode with the same reference and verify the initial catalog.
                code, seeded = request(port, message("tools/list", f"seed-{index}"), auth)
                if code != 200 or len(seeded["result"]["tools"]) != 1:
                    raise RuntimeError("Could not establish the security reference")
                for case in group:
                    rows.append(observe(case, arm, port, auth))
                    # Keep policy throughput controls from contaminating classification.
                    if arm != "direct":
                        time.sleep(0.04)
    return rows


def summarize(rows, latency_stats):
    result = {}
    for arm in ARMS:
        selected = [row for row in rows if row["arm"] == arm]
        totals = Counter(row["label"] for row in selected)
        alerts = Counter(row["label"] for row in selected if row["blocked"])
        table = {}
        for row in selected:
            category = table.setdefault(row["category"], {"count": 0, "blocked": 0})
            category["count"] += 1
            category["blocked"] += row["blocked"]
        result[arm] = {
            "tp": alerts["violation"], "fn": totals["violation"] - alerts["violation"],
            "fp": alerts["normal"], "tn": totals["normal"] - alerts["normal"],
            "detection_rate": alerts["violation"] / totals["violation"],
            "miss_rate": 1 - alerts["violation"] / totals["violation"],
            "false_positive_rate": alerts["normal"] / totals["normal"],
            "normal_completion_rate": 1 - alerts["normal"] / totals["normal"],
            "normal_latency_us": latency_stats([r["elapsed_us"] for r in selected if r["label"] == "normal"]),
            "categories": table,
        }
    for arm in ARMS:
        result[arm]["normal_p50_overhead_us"] = (result[arm]["normal_latency_us"]["p50"] -
                                                  result["direct"]["normal_latency_us"]["p50"])
    return result
