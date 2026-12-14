"""Hold just the tested gateway's stderr pipe full across a real SSE cancellation."""
import argparse
from contextlib import closing
import fcntl
from http.client import HTTPConnection
import os
from pathlib import Path
import tempfile
from time import monotonic, sleep

from m1 import documents_server, gateway_process
from m2 import StreamFixture, cancelled, stream_connection
from m4 import env_for
from agents.deterministic import exchange, message
from s2_principals import write
from tools.v2_stream_experiment import digest
from u1_capacity import metrics


def run(binary, baseline, hold_at_exit=False):
    read_fd, write_fd = os.pipe()
    capacity = fcntl.fcntl(write_fd, fcntl.F_GETPIPE_SZ)
    with os.fdopen(read_fd, "rb", buffering=0) as reader, os.fdopen(write_fd, "wb", buffering=0) as writer:
        with documents_server() as left, documents_server(StreamFixture) as right:
            env = {**env_for("", "off"), "MCPGUARD_METRICS": "on"}
            with gateway_process(str(binary), left, right, stderr=writer, env=env, include_pid=True) as (port, pid):
                cancelled.clear()
                assert metrics(port)["mcpguard_proxy_cancelled_total"] == 0
                with stream_connection(port, "cancel") as connection:
                    with closing(connection.getresponse()) as response:
                        assert response.status == 200 and response.readline().startswith(b"data: ")
                        os.set_blocking(write_fd, False)
                        try:
                            assert writer.write(b"x" * capacity) == capacity
                        finally:
                            os.set_blocking(write_fd, True)
                try:
                    end = monotonic() + .6
                    while not cancelled.is_set() and monotonic() < end:
                        wait = Path(f"/proc/{pid}/wchan").read_text()
                        if "pipe_write" in wait:
                            break
                        sleep(.005)
                    channel = Path(f"/proc/{pid}/wchan").read_text()
                    try:
                        with closing(HTTPConnection("127.0.0.1", port, timeout=.35)) as http:
                            http.request("GET", "/metrics")
                            with closing(http.getresponse()) as result:
                                replied = result.status == 200 and b"mcpguard_proxy_cancelled_total 1\n" in result.read()
                    except TimeoutError:
                        replied = False
                    eof = cancelled.is_set()
                finally:
                    if not hold_at_exit:
                        assert reader.read(capacity) == b"x" * capacity
                assert cancelled.wait(.75)
                assert exchange(port, message("ping", 78))[0] == 200
                drained = metrics(port)
                assert drained["mcpguard_proxy_cancelled_total"] == 1 and drained["mcpguard_upstream_requests"] == 0
                assert not drained["mcpguard_proxy_request_contexts"]
            writer.close()
            if hold_at_exit:
                assert reader.read(capacity) == b"x" * capacity
            log = reader.read().decode()
    report = {"pipe_bytes": capacity, "wait_channel": channel, "peer_eof_before_read": eof,
              "metrics_before_read": replied, "cancellations": 1, "ping_after_read": 200, "diagnostic": log}
    if baseline:
        assert "pipe_write" in channel and not eof and not replied, report
    elif hold_at_exit:
        assert eof and replied and not log, report
    else:
        assert eof and replied and "request=cancelled count=1" in log, report
    return report


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("--baseline", action="store_true")
    cli.add_argument("--output", type=Path)
    args = cli.parse_args()
    binary = args.gateway.resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="cancel-output-") as tmp:
        out = args.output or Path(tmp) / "evidence"
        out.mkdir()
        report = run(binary, args.baseline)
        if not args.baseline:
            report["full_pipe_until_process_exit"] = run(binary, False, hold_at_exit=True)
        write(out / "report.json", report)
        write(out / "manifest.json", {"gateway_sha256": digest(binary), "runner_sha256": digest(Path(__file__)),
              "baseline": args.baseline, "sha256": {"report.json": digest(out / "report.json")}})
        print(report)
