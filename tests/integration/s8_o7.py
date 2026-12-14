"""Verify compound and partial diagnoses against a new local fan-out request."""
import argparse
from contextlib import ExitStack
from copy import deepcopy
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import socket
import tempfile
from uuid import uuid4

from m1 import documents_server, gateway_process
from agents.deterministic import exchange, message
from h2_telemetry_retention import Receiver, wait
from m4 import env_for
from s2_principals import write
from servers.documents import DocumentsHandler
from tools.o7_spool import candidates, collector_rows
from tools.trace_report import read_rows
from tools.v2_stream_experiment import digest, tree_hash
from u3_registry import TOKEN, entry, publish
from u9_telemetry_backoff import metrics, start_collector


class BusyCatalog(DocumentsHandler):
    seen = 0

    def dispatch(self, incoming):
        assert incoming["method"] == "tools/list"
        type(self).seen += 1
        self.reply(incoming["id"], status=503, error={"code": -32000, "message": "synthetic service unavailable"})


def verify(binary, output, root):
    audit = output / "audit.jsonl"
    config = output / "routes.json"
    trace = uuid4().hex
    with ExitStack() as stack:
        collector = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), Receiver, bind_and_activate=False))
        collector.server_bind()
        collector.available, collector.batches = True, []
        start_collector(collector, stack)
        healthy = stack.enter_context(documents_server())
        busy = stack.enter_context(documents_server(BusyCatalog))
        closed = stack.enter_context(socket.socket())
        closed.bind(("127.0.0.1", 0))
        publish(config, entry("healthy", healthy), entry("busy", busy), entry("closed", closed.getsockname()[1]))
        env = {**env_for("", "off"), "MCPGUARD_TOKEN": TOKEN, "MCPGUARD_ROUTE_CONFIG": str(config),
               "MCPGUARD_METRICS": "on", "MCPGUARD_TRACE_LOG": str(audit),
               "MCPGUARD_OTLP_PORT": str(collector.server_port), "MCPGUARD_OTLP_SPOOL": str(root / "spool.sqlite"),
               "MCPGUARD_OTLP_SPOOL_PROFILE": "diagnostic"}
        with gateway_process(str(binary), env=env) as port:
            status, body = exchange(port, message("tools/list", "independent-compound"),
                {"Authorization": "Bearer " + TOKEN, "traceparent": f"00-{trace}-1234567890abcdef-01"})
            assert status == 200 and BusyCatalog.seen == 1
            assert [tool["name"] for tool in body["result"]["tools"]] == ["healthy__search"]
            wait(lambda: metrics(port)["mcpguard_telemetry_export_spans_delivered_total"] >= 5)

    records = list(collector_rows(collector.batches))
    [compound] = candidates(records)
    def located(result):
        return {(row["server"], row["boundary"]) for row in result["candidates"] if row["evidence"] == "observed"}

    truth = {("closed", "connect_failure"), ("busy", "upstream_http")}
    assert compound["status"] == "COMPOUND" and located(compound) == truth and compound["trace_id"] == trace
    assert compound["root_cause"] == "unresolved"
    structure = [{**row, "attributes": {}} for row in records]
    [empty] = candidates(structure)
    assert empty["status"] == "ABSTAIN" and not located(empty)
    [assisted] = candidates([*structure, *read_rows([audit])])
    assert located(assisted) == truth and assisted["status"] == "COMPOUND"

    without_root = [row for row in records if row["event"] != "mcp.gateway.receive"]
    [partial] = candidates(without_root)
    assert located(partial) == truth and "gateway_terminal_missing" in partial["observation_gaps"]
    [terminal_only] = candidates([row for row in records if row["event"] == "mcp.gateway.receive"])
    assert terminal_only["status"] == "ABSTAIN" and "gateway_terminal_without_upstream" in terminal_only["observation_gaps"]
    disagreement = deepcopy(next(row for row in records if row["attributes"].get("mcp.upstream.name") == "busy"))
    disagreement["attributes"]["mcp.transport.submitted"] = False
    [conflicted] = candidates([*records, disagreement])
    assert "conflicting_span" in conflicted["observation_gaps"] and located(conflicted) == {("closed", "connect_failure")}
    write(output / "collector.json", collector.batches)
    write(output / "truth.json", {"http_status": status, "visible_tools": ["healthy__search"], "failures": sorted(truth)})
    report = {"compound": compound, "structural_only": empty, "with_local_audit": assisted,
              "missing_gateway_terminal": partial, "gateway_terminal_only": terminal_only, "conflicting_observation": conflicted}
    write(output / "report.json", report)
    write(output / "manifest.json", {"gateway_sha256": digest(binary), "source_tree_sha256": tree_hash(),
        "runner_sha256": digest(Path(__file__)), "diagnosis_sha256": digest(Path(__file__).parents[2] / "tools/o7_spool.py"),
        "sha256": {item.name: digest(item) for item in output.iterdir()}})
    print(json.dumps({key: result["status"] for key, result in report.items()}))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("--output", type=Path)
    args = cli.parse_args()
    with tempfile.TemporaryDirectory(prefix="s8-o7-") as temp:
        root = Path(temp)
        output = args.output or root / "results"
        output.mkdir()
        verify(args.gateway.resolve(strict=True), output, root)
