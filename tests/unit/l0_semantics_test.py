"""Mutation checks run against a copy of the independent loopback observations."""
from hashlib import sha256
import json
from pathlib import Path
import shutil
import tempfile
import unittest

from tools.s11_semantic_acceptance import check_response, verify, verify_descriptors


class WireTest(unittest.TestCase):
    def setUp(self):
        self.wire = {"status": 200, "protocol": "HTTP/1.1", "media": "application/json",
                     "body": '{"jsonrpc":"2.0","id":1,"result":{"resultType":"complete","structuredContent":{"total":42}}}'}

    def test_rpc_id_type(self):
        with self.assertRaisesRegex(ValueError, "envelope"):
            check_response("add", True, self.wire)

    def test_descriptor_replacement_and_unrelated_pair(self):
        def terminal(pair, drained):
            return {"fd_before": 3, "fd_after": 3, "descriptors": {"cold": ["log"],
                    "after_first_catalog": ["log", *pair], "drained": ["log", *drained]}}
        pipe = ["pipe:[1]"] * 2
        verify_descriptors(terminal(pipe, pipe))
        with self.assertRaisesRegex(ValueError, "steady-state descriptor"):
            verify_descriptors(terminal(pipe, ["pipe:[2]"] * 2))
        for invalid in (["socket:[1]"] * 2, ["pipe:[1]", "pipe:[2]"], ["log", "log"]):
            with self.assertRaisesRegex(ValueError, "startup descriptor"):
                verify_descriptors(terminal(invalid, invalid))

    def test_http_success_with_wrong_sum(self):
        with self.assertRaisesRegex(ValueError, "arithmetic"):
            check_response("add", 1, {**self.wire, "body": self.wire["body"].replace("42", "41")})

    def test_missing_stream_terminal(self):
        notices = [json.dumps({"jsonrpc": "2.0", "method": "notifications/progress",
                               "params": {"progressToken": "proof", "progress": i}}) for i in range(1, 5)]
        with self.assertRaisesRegex(ValueError, "event count"):
            check_response("stream", "proof", {**self.wire, "media": "text/event-stream",
                                              "body": "".join(f"data: {line}\n\n" for line in notices)})


def check_mutations(artifact):
    # Recompute the affected digest so the semantic checks must detect the inconsistency.
    cases = [
        ("upstream.json", lambda row: row["cancel-1"].update(parent_span=row["cancel-0"]["parent_span"]), "upstream close"),
        ("upstream.json", lambda row: row["cancel-0"].update(peer_eof=False), "upstream close"),
        ("terminal.json", lambda row: row["metrics"].update(mcpguard_proxy_request_contexts=1), "resource"),
        ("terminal.json", lambda row: row.update(fd_after=row["fd_before"] + 2), "descriptor"),
        ("collector.json", lambda row: row.append(row[0]), "collector"),
        ("responses.json", lambda row: row["stream-0"].update(body=row["stream-0"]["body"].replace('"total":42', '"total":99')), "arithmetic"),
    ]
    for name, mutate, expected in cases:
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp) / "sample"
            shutil.copytree(artifact, copy)
            target = copy / name
            data = json.loads(target.read_text())
            mutate(data)
            target.write_text(json.dumps(data))
            manifest = json.loads((copy / "manifest.json").read_text())
            manifest["sha256"][name] = sha256(target.read_bytes()).hexdigest()
            (copy / "manifest.json").write_text(json.dumps(manifest))
            with unittest.TestCase().assertRaisesRegex(ValueError, expected):
                verify(copy)
    return len(cases)
