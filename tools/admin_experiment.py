"""Run one fixed, unprivileged local experiment for the management job worker."""
import ctypes
import json
import os
from pathlib import Path
import resource
import select
import signal
import subprocess
import sys

PR_SET_PDEATHSIG = 1


def run_workflow(root, binary, output):
    sys.path[:0] = [str(root), str(root / "tests/integration")]
    from u7_diagnosis_workflow import scenario
    from tools.trace_report import propagation_graph, read_rows

    work = Path(output)
    work.mkdir()
    os.environ["MCPGUARD_PY_TRACE_LOG"] = str(work / "agent.jsonl")
    scenario(binary, work, workflow_only=True)
    graph = propagation_graph(read_rows([work / "agent.jsonl", work / "gateway.jsonl"]))
    (work / "trace.json").write_text(json.dumps(graph, indent=2), encoding="utf-8")
    print("Recorded diagnostic workflow and its gateway trace", flush=True)


def supervise(parent, arguments):
    """Watch the original gateway and kill only this launcher's private group on loss."""
    group = os.getpgrp()
    if os.getpid() != group or os.getppid() != parent:
        raise RuntimeError("Experiment supervisor has no verified parent or private process group")
    parent_fd = os.pidfd_open(parent)
    try:
        # Wake a stopped supervisor when its parent dies. The pidfd still decides whether
        # the gateway exited, since Linux associates the death signal with the spawning thread.
        prctl = ctypes.CDLL(None, use_errno=True).prctl
        if prctl(PR_SET_PDEATHSIG, ctypes.c_ulong(signal.SIGCONT), ctypes.c_ulong(0), ctypes.c_ulong(0), ctypes.c_ulong(0)) != 0:
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error))
        if os.getppid() != parent:
            raise RuntimeError("Gateway exited while the experiment was starting")
        watcher = select.poll()
        watcher.register(parent_fd, select.POLLIN)
        if watcher.poll(0):
            raise RuntimeError("Gateway exited before worker launch")
        with subprocess.Popen([sys.executable, "-B", *arguments]) as worker:
            try:
                worker_fd = os.pidfd_open(worker.pid)
                try:
                    watcher.register(worker_fd, select.POLLIN)
                    events = dict(watcher.poll())
                    if parent_fd in events:
                        os.killpg(group, signal.SIGKILL)
                    return worker.wait()
                finally:
                    os.close(worker_fd)
            except BaseException:
                os.killpg(group, signal.SIGKILL)
                raise
    finally:
        os.close(parent_fd)


def main():
    if os.geteuid() == 0:
        raise PermissionError("Experiments require an unprivileged account")
    root = Path(__file__).resolve().parents[1]
    if sys.argv[1] == "--workflow-worker":
        run_workflow(root, *sys.argv[2:])
        return 0
    if sys.argv[1] == "--course-worker":
        sys.path.insert(0, str(root))
        from tools.course_probe import run
        run(Path(sys.argv[2]), int(sys.argv[3]))
        return 0
    parent, name, binary, output, count, baseline, raw_pattern = sys.argv[1:]
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_FSIZE, (2 * 1024 * 1024,) * 2)
    os.chdir(root)
    common = ["--gateway", binary, "--output", output]
    if name == "workflow":
        arguments = ["-I", str(Path(__file__).resolve()), "--workflow-worker", binary, output]
    elif name == "course" and count in ("1", "2", "3", "4", "5"):
        arguments = ["-I", str(Path(__file__).resolve()), "--course-worker", output, count]
    elif name == "diagnosis":
        arguments = [str(root / "tests/integration/u9_diagnosis_holdout.py"), binary, "--output", output]
    else:
        modules = {
            "stream": ("v2_stream_experiment", ["--per-case", str(int(count))]),
            "security": ("v2_security_experiment", ["--raw-pattern-gateway", raw_pattern]),
            "resilience": ("v2_resilience_experiment", []),
            "performance": ("v2_performance_experiment", ["--baseline", baseline, "--count", str(int(count))]),
            "operations": ("v2_operations_experiment", []),
        }
        module, extra = modules[name]
        arguments = ["-m", "tools." + module, *common, *extra]
    result = supervise(int(parent), arguments)
    return result if result >= 0 else 128 - result


if __name__ == "__main__":
    sys.exit(main())
