"""Compare read-only task recovery arms over the real gateway."""
import argparse
import json
from pathlib import Path
import tempfile

from m1 import documents_server, gateway_process
from m4 import env_for
from servers.operations import OperationsHandler
from agents.recovery import run_task


def run(binary):
    with tempfile.TemporaryDirectory() as temp, documents_server() as docs, \
            documents_server(OperationsHandler) as ops:
        config = Path(temp) / "faults.json"

        def rules(*cases):
            config.write_text(json.dumps({"rules": [
                {"id": name, "direction": "response", "requestId": name, "action": "http",
                 "value": status} for name, status in cases
            ]}), encoding="utf-8")

        rules(("retry-lookup-1", 503))
        with gateway_process(binary, docs, ops, env=env_for(config, "off")) as port:
            result = run_task(port)
            assert result["outcome"] == "completed" and result["total"] == 3
            assert [a["http_status"] for a in result["attempts"]] == [200, 200]

        with gateway_process(binary, docs, ops, env=env_for(config)) as port:
            result = run_task(port, task_id="retry")
            assert result["outcome"] == "failed" and len(result["attempts"]) == 1
            result = run_task(port, task_id="retry", recovery=True)
            assert result["outcome"] == "completed" and result["total"] == 3
            assert [a["http_status"] for a in result["attempts"]] == [503, 200, 200]
            assert len({a["request_id"] for a in result["attempts"]}) == 3

        rules(("fallback-compute-1", 502), ("fallback-compute-2", 503))
        with gateway_process(binary, docs, ops, env=env_for(config)) as port:
            result = run_task(port, recovery=True, task_id="fallback")
            assert result["outcome"] == "degraded" and result["total"] == 3
            assert [a["http_status"] for a in result["attempts"]] == [200, 502, 503]

        token = "fixture-generated-local-token-0123456789"
        with gateway_process(binary, docs, ops, env={**env_for(config, "off"),
                                                     "MCPGUARD_TOKEN": token}) as port:
            result = run_task(port, recovery=True)
            assert result["outcome"] == "failed" and result["reason"] == "http_rejected"
            assert [a["http_status"] for a in result["attempts"]] == [401]


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("binary")
    run(parser.parse_args().binary)
