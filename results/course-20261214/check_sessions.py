"""Join the two local, stopped demo directories to their Chrome receipts. Does not start services."""
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]


def read(p):
    return json.loads(p.read_bytes())


def check(number):
    browser = read(HERE / f"browser-final/round-{number}.json")
    folder = Path(browser["session"]).resolve(strict=True)
    assert folder.parent == (Path.home() / ".cache/mcpguard/demo").resolve()
    assert browser["exited"] and not (folder / "session.json").exists()
    assert browser["readerDisabled"] and browser["readerPost"] == 403 and not browser["errors"]
    assert browser["reconnected"] and browser["offline"]
    assert all(row["width"] == row["scroll"] for row in browser["dimensions"])
    for url, item in browser["assets"].items():
        asset = ROOT / "web-admin/dist" / ("index.html" if url == "/" else url[1:])
        assert item["status"] == 200 and sha256(asset.read_bytes()).hexdigest() == item["sha256"]
    with closing(sqlite3.connect((folder/"routes.sqlite").as_uri()+"?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        rows = [dict(row) for row in db.execute("SELECT ticket,operation,outcome,recorded_at FROM route_control_audit_v1 ORDER BY seq")]
        assert db.execute("SELECT stopped FROM route_fault_switch_v1 WHERE id=1").fetchone()[0] == 1
    mapping = {"/approve":"approve", "/reload":"reload", "/faults/stop":"stop_faults", "/experiments/run":"experiment_run"}
    assert len(rows) == len(browser["controls"]) == 9
    for item, row in zip(browser["controls"], rows, strict=True):
        assert row["operation"] == mapping[item["uri"]] and item["control_epoch"] == browser["epoch"]
        assert row["ticket"] == item["ticket"] and item["status"] == 202 and row["outcome"] == "published"
    steps = browser["steps"]
    assert [s["status"] for s in steps[1:]] == [200,403,200,503,200]
    assert len({s["traceId"] for s in steps}) == 6
    assert steps[1]["approved"] == steps[2]["approved"] != steps[2]["pending"]
    assert all(s["approved"] == steps[2]["pending"] and s["pending"] is None for s in steps[3:])
    graph = read(folder / "trace.json")
    traces = []
    for step, item in enumerate(steps):
        result, = (folder / "jobs").glob(f"job-{item['id']}-*/results")
        trace = read(result / "trace.json")
        assert {x["id"][0] for x in trace["nodes"]} == {item["traceId"]}
        if step:
            assert read(result / "report.json") == {k:v for k,v in item.items() if k not in ("id","traceId")}
            assert [n for n in graph["nodes"] if n["id"][0] == item["traceId"]] == trace["nodes"]
        else:
            assert read(result / "workflow.json") == item["flow"]
            assert not any(n["id"][0] == item["traceId"] for n in graph["nodes"])
        traces.append({"job_id":item["id"],"trace":trace})
    return {"session":folder.name,"epoch":browser["epoch"],"stopped":True,"private_session_removed":True,
            "audit_scope":"sqlite_commit","audit":rows,"graphs":traces}


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Assertions required")
    rounds = [check(i) for i in (1,2)]
    assert rounds[0]["epoch"] != rounds[1]["epoch"] and rounds[0]["session"] != rounds[1]["session"]
    print(json.dumps(rounds,indent=2))
