"""Recompute the R1 table from the preserved per-window records, without network access."""
from collections import Counter, defaultdict
from hashlib import sha256
import json
from pathlib import Path


ROOT = Path(__file__).resolve().parent


def read(path):
    return json.loads(path.read_bytes())


def summarize(variant):
    base = ROOT / variant
    manifest = read(base / "manifest.json")
    for name, digest in manifest["sha256"].items():
        raw = (base / name).read_bytes()
        assert sha256(raw).hexdigest() == digest
        assert b"Bearer " not in raw and b"PRIVATE KEY" not in raw and b"Authorization" not in raw
    plan = read(base / "plan.json")
    assert manifest["gateway_sha256"] == plan["gateway_sha256"]
    totals = defaultdict(Counter)
    wall_range, credentials = [], set()
    for index, (probe, arm) in enumerate(plan["arms"]):
        case = read(base / f"run-{index:02d}.json")
        assert (case["observer"], case["profile"]) == (probe, arm)
        observed = case["endpoint_observations"]
        summary = totals[arm + ("+observer" if probe else "")]
        summary["windows"] += 1
        offsets = [row["wall_ns"] - row["mono_ns"] for row in observed + case["handles"]]
        wall_range.append(max(offsets) - min(offsets))
        events = [row["event"] for row in observed]
        assert events[:2] == ["listening"] * 2 and events[-3:] == ["stopped", "stopped", "tmp-removed"]
        assert events.count("gateway-ready") == events.count("gateway-stopped") == 2
        assert [row["upstream"] for row in observed if row["event"] in ("overlap", "drained")] == [2, 0, 0]
        connections = [row for row in observed if row["event"] == "handshake"]
        issuer, leaf = (case["certificates"][item] for item in ("issuer", "leaf"))
        for record in (issuer, leaf):
            assert record["sha256"] not in credentials
            credentials.add(record["sha256"])
            assert all(record["not_before_s"] <= row["wall_ns"] // 10**9 < record["not_after_s"] for row in connections)
        tls = [row for row in case["gateway_transfers"] if row["server"] in ("left", "right")]
        requests = [row for row in observed if row["event"] == "request"]
        assert len(tls) == len(requests)
        summary["tls_transfers"] += len(tls)
        summary["tls_verification_failures"] += sum(row["curl_code"] == 60 for row in tls)
        summary["handshakes"] += len(connections)
        summary["tls_session_resumptions"] += sum(row["session_reused"] for row in connections)
        summary["connection_reuses"] += len(requests) - len(connections)
        summary["approved_calls_ok"] += sum(row["http"] == 200 and row["semantic_ok"] for row in case["client"])
        summary["stale_credential_rejections"] += sum(row["http"] == 401 for row in tls)
        assert all(row["authorized"] or (row["known_stale"] and row["peer"] == "left") for row in requests)
        handles = defaultdict(list)
        for row in case["handles"]:
            assert row["valid"] == 1
            handles[(row["phase"], row["handle"])].append(row["event"])
        assert all(sequence == ["init", "add", "remove", "cleanup"] for sequence in handles.values())
        assert len(handles) == (len(case["gateway_transfers"]) if probe else 0)
        summary["observed_handles_all_protocols"] += len(handles)
    report = read(base / "report.json")
    assert len(plan["arms"]) == report["windows"] == 10
    for key, reference in (("tls_transfers", "tls_transfers"), ("tls_verification_failures", "verification_failures"),
                           ("approved_calls_ok", "ordinary_requests"), ("observed_handles_all_protocols", "observed_handles"),
                           ("connection_reuses", "reuse_count"), ("handshakes", "handshakes"),
                           ("stale_credential_rejections", "expected_stale_rejections")):
        assert sum(arm[key] for arm in totals.values()) == report[reference]
    controls = {}
    for name in plan["negative_controls"]:
        control = read(base / (name + ".json"))
        assert control["http"] == 502 and not any(row["event"] == "request" for row in control["endpoint_observations"])
        assert control["gateway_transfers"][0]["curl_code"] == 60
        assert (control["configured"]["sha256"] != control["issuer"]["sha256"]) == (name == "wrong-ca")
        controls[name] = next(row["tls_verify_result"] for row in control["handles"] if row["event"] == "remove")
    return {"windows_by_profile": totals, "control_ssl_verify_results": controls,
            "max_observed_wall_minus_mono_range_ns_within_window": max(wall_range)}


if __name__ == "__main__":
    print(json.dumps({name: summarize(name) for name in ("Release", "Debug")}, indent=2))
