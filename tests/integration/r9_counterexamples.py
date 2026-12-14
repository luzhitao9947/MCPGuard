"""Mutate rehashed copies of a bounded R9 probe. Never read or modify an active window."""
import argparse
import json
from pathlib import Path
import shutil
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools.r9_common import digest, line
from tools.r9_validate import verify
from tools.s11_semantic_acceptance import check, decode


def exercise(probe, candidate):
    original = decode((probe / "manifest.json").read_bytes())
    check(decode((probe / "exit.json").read_bytes())["state"] == "probe_verified", "requires a finished probe")
    check(verify(probe, candidate)["scope"] == "probe", "refuse a formal run")
    rejects = {}
    with tempfile.TemporaryDirectory(prefix="r9-counterexamples-") as native:
        scratch = Path(native)
        for name in original:
            shutil.copyfile(probe / name, scratch / name)

        def reject(label, name, mutate):
            path = scratch / name
            rows = [decode(row) for row in path.read_bytes().splitlines()]
            mutate(rows)
            path.write_bytes(b"".join(map(line, rows)))
            (scratch / "manifest.json").write_bytes(line({**original, name: digest(path)}))
            try:
                verify(scratch, candidate)
            except (ValueError, KeyError) as error:
                rejects[label] = str(error)
            else:
                raise AssertionError("accepted " + label)
            shutil.copyfile(probe / name, path)

        def wrong_sum(rows):
            row = next(r for r in rows if r["id"] == "2")
            response = decode(row["body"])
            response["result"]["structuredContent"]["total"] = 43
            row["body"] = json.dumps(response)

        def cancel(rows):
            return next(row for row in rows if row.get("termination") == "eof")

        reject("rpc_value", "responses.jsonl", wrong_sum)
        reject("schedule", "plan.jsonl", lambda rows: rows[1].update(offset_ns=1))
        reject("miss", "responses.jsonl", lambda rows: rows[1].update(sent=False))
        reject("reset", "upstream.jsonl", lambda rows: cancel(rows).update(termination="ConnectionResetError"))
        reject("other_peer", "upstream.jsonl", lambda rows: cancel(rows).update(parent_span="a" * 16))
        reject("eof_before_client", "upstream.jsonl", lambda rows: cancel(rows).update(termination_ns=1))
        reject("lost_post", "collector.jsonl", lambda rows: rows.pop())
        reject("duplicate_post", "collector.jsonl", lambda rows: rows.append(rows[0]))
        reject("principal", "gateway.jsonl", lambda rows: rows[-1]["attributes"].update({"mcp.client.id": "other"}))
        reject("different_pid", "timeline.jsonl", lambda rows: rows[0]["gateway"].update(pid=0))
        reject("restart", "terminal.json", lambda rows: rows[0].update(nonce="other"))
        reject("file_descriptor", "terminal.json", lambda rows: rows[0]["fd"]["descriptors"].append("socket:[0]"))
        reject("generated", "terminal.json", lambda rows: rows[0]["final"].update(
            mcpguard_telemetry_spool_generated_critical_spans_total=0))
        reject("retained", "terminal.json", lambda rows: rows[0]["final"].update(mcpguard_upstream_requests=1))
    return rejects


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("probe", type=Path)
    cli.add_argument("--gateway-sha256", required=True)
    options = cli.parse_args()
    print(json.dumps(exercise(options.probe, options.gateway_sha256), indent=2))
