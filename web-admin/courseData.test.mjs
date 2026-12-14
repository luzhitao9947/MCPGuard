import assert from "node:assert/strict";
import test from "node:test";
import { checkProbe, jobMatches, labelLimit, observation, recover } from "./src/courseData.ts";

const epoch = "session-a";
const original = "a".repeat(64);
const changed = "b".repeat(64);
const statusKey = "http.response.status_code";
const job = (step) => ({ job_id: step + 11, experiment_id: step ? "course" : "workflow", step,
  state: "SUCCEEDED", finished_at: 42 });

function probe(step) {
  const status = [0, 200, 403, 200, 503, 200][step];
  const reply = { jsonrpc: "2.0", id: "course-fault" };
  const spans = [{ event: "mcp.gateway.receive", attributes: { [statusKey]: status } }];
  if (step === 2) {
    reply.error = { code: -32603, message: "Gateway policy blocked the operation",
      data: { reason: "definition_quarantined" } };
    spans.push({ event: "mcp.security.inspect", attributes: {
      "mcp.security.decision": "DENY", "mcp.security.reason": "definition_quarantined" } });
  } else if (step === 4) {
    reply.error = { code: -32603, message: "Synthetic gateway fault" };
    spans.push({ event: "mcp.fault.evaluate", attributes: {
      "fault.injected": true, "fault.outcome": "applied", "fault.rule_id": "course-fault",
      "fault.injection_point": "pre_request", "fault.value": 503 } });
  } else {
    reply.result = { resultType: "complete", structuredContent: {
      variant: step === 1 ? "stable" : "schema", provenance: "synthetic_fixture" } };
    spans.push({ event: "mcp.upstream.request", attributes: { "mcp.method": "tools/call", [statusKey]: 200 } });
  }
  return { step, control_epoch: epoch, trace_id: String(step).repeat(32), request_id: "course-fault",
    tool: "catalog__inspect", status, duration_us: 230, reply, spans, approved: step > 2 ? changed : original,
    pending: step === 2 ? changed : null, definition: { name: "inspect",
      inputSchema: { properties: { label: { maxLength: step === 1 ? 32 : 8 } } } } };
}

function result(step, report) {
  const traceId = report.trace_id ?? "d".repeat(32);
  const source = [traceId, "1".repeat(16)], target = [traceId, "2".repeat(16)];
  const nodes = [{ id: source, event: "mcp.gateway.receive", failed: false },
    { id: target, event: "mcp.protocol.validate", failed: false }];
  const trace = { nodes, edges: [{ source, target, relation: "parent" }] };
  return { job_id: job(step).job_id, files: { "trace.json": JSON.stringify(trace),
    [step ? "report.json" : "workflow.json"]: JSON.stringify(report) } };
}

test("each stage links its own job and trace, then carries the pending fingerprint to recovery", () => {
  const observations = [];
  for (const step of [1, 2, 3, 4, 5]) {
    const j = job(step);
    observations[step] = observation(j, result(step, probe(step)), j.job_id, step, epoch, observations);
  }
  const probes = observations.slice(1).map(o => o.probe);
  assert.deepEqual(probes.map(p => p.status), [200, 403, 200, 503, 200]);
  assert.deepEqual(probes.map(labelLimit), [32, 8, 8, 8, 8]);
  assert.equal(probes[1].pending, probes[4].approved);
});

test("discard stale session, job, result, stage, unfinished task and malformed output", () => {
  const j = job(1), r = result(1, probe(1));
  const accept = (task, data) => observation(task, data, j.job_id, 1, epoch, []);
  assert.equal(jobMatches({ ...j, experiment_id: "workflow" }, j.job_id, 1), false);
  assert.equal(jobMatches(j, j.job_id, 2), false);
  assert.equal(jobMatches(job(6), job(6).job_id, 6), false);
  assert.throws(() => accept({ ...j, job_id: 7 }, r));
  assert.throws(() => accept(j, { ...r, job_id: 7 }));
  assert.throws(() => accept(j, result(1, { ...probe(1), control_epoch: "previous-session" })));
  assert.throws(() => accept({ ...j, state: "FAILED" }, r));
  assert.throws(() => accept({ ...j, finished_at: null }, r));
  r.files["report.json"] = "{";
  assert.throws(() => accept(j, r), SyntaxError);
});

test("matching fingerprints alone cannot bind an earlier session or different step", () => {
  for (const override of [{ control_epoch: "expired" }, { step: 5 }]) {
    const staleBase = { ...probe(1), ...override };
    const staleChange = { ...probe(2), ...override };
    assert.throws(() => checkProbe(probe(2), 2, epoch, staleBase));
    assert.throws(() => checkProbe(probe(3), 3, epoch, staleBase, probe(2)));
    assert.throws(() => checkProbe(probe(3), 3, epoch, probe(1), staleChange));
  }
});

test("trace from a different probe, a previous job or without parent evidence cannot be attached", () => {
  const j = job(1), r = result(1, probe(1));
  const accept = (previous = []) => observation(j, r, j.job_id, 1, epoch, previous);
  assert.throws(() => accept([{ id: 5, traceId: probe(1).trace_id }]));
  const trace = JSON.parse(r.files["trace.json"]);
  r.files["trace.json"] = result(2, probe(2)).files["trace.json"];
  assert.throws(() => accept());
  r.files["trace.json"] = JSON.stringify({ ...trace, edges: [] });
  assert.throws(() => accept());
  const parent = trace.edges[0];
  for (const target of [parent.source, ["f".repeat(32), parent.target[1]], [parent.source[0], "9".repeat(16)]]) {
    r.files["trace.json"] = JSON.stringify({ ...trace, edges: [{ ...parent, target }] });
    assert.throws(() => accept());
  }
});

test("HTTP 200 requires a matching RPC, successful tool result, real call and approved version", () => {
  const current = probe(3), verify = p => checkProbe(p, 3, epoch, probe(1), probe(2));
  assert.throws(() => verify({ ...current, approved: original }));
  assert.throws(() => verify({ ...current, pending: changed }));
  assert.throws(() => verify({ ...current, reply: { ...current.reply, id: "foreign" } }));
  assert.throws(() => verify({ ...current, definition: probe(1).definition }));
  assert.throws(() => verify({ ...current, spans: current.spans.slice(0, 1) }));
  current.reply.result.isError = true;
  assert.throws(() => verify(current));
});

test("authentication errors and uncorroborated HTTP 403 do not prove definition quarantine", () => {
  const p = probe(2), verify = value => checkProbe(value, 2, epoch, probe(1));
  assert.throws(() => verify({ ...p, pending: original }));
  assert.throws(() => verify({ ...p, spans: p.spans.slice(0, 1) }));
  assert.throws(() => verify({ ...p, reply: { ...p.reply, error: { code: -32603, message: "definition_quarantined" } } }));
  p.reply.error.data.reason = "forbidden";
  assert.throws(() => verify(p));
  p.spans[1].attributes["mcp.security.reason"] = "forbidden";
  assert.throws(() => verify(p));
});

test("HTTP 503 must be linked to an applied preset rule for this request", () => {
  for (const override of [{ "fault.injected": false }, { "fault.outcome": "skipped" },
    { "fault.rule_id": "another" }, { "fault.injection_point": "post_response" }, { "fault.value": 502 }]) {
    const p = probe(4);
    Object.assign(p.spans[1].attributes, override);
    assert.throws(() => checkProbe(p, 4, epoch, probe(1), probe(2)));
  }
});

function diagnosis() {
  const attempt = id => ({ id, status: 200, outcome: "ok" });
  const step = (id, provenance) => ({ outcome: "ok", attempts: [attempt(id)], data: { provenance } });
  const steps = { logs: step("log", "fixture"), metrics: step("sample", "observed"), active: step("tcp", "observed") };
  steps.active.data.tcp_status = "connected";
  steps.logs.data.entries = [{message:"test"}];
  steps.metrics.data.metrics = {active:2};
  steps.active.data.elapsed_us = 103;
  return { outcome: "complete", tcp_status: "connected", steps };
}

test("diagnosis requires successful final attempts, fixture logs and observed TCP connectivity", () => {
  const workflow = diagnosis(), {steps} = workflow;
  const read = () => observation(job(0), result(0, workflow), job(0).job_id, 0, epoch, []);
  assert.deepEqual(read().workflow, workflow);
  steps.metrics.attempts.push({ id:"retry", status:503, outcome:"error" });
  assert.throws(read);
  steps.metrics.attempts.pop();
  steps.active.data.tcp_status = "failed";
  assert.throws(read);
  steps.active.data.tcp_status = "connected";
  steps.logs.data.provenance = "observed";
  assert.throws(read);
});

test("missing data cannot produce a verified but empty diagnostic card", () => {
  for (const [name, field] of [["logs","entries"],["metrics","metrics"],["active","elapsed_us"]]) {
    const workflow = diagnosis();
    delete workflow.steps[name].data[field];
    assert.throws(()=>observation(job(0),result(0,workflow),job(0).job_id,0,epoch,[]));
  }
});

test("reader preserves failed attempts and can still observe a valid retry", async () => {
  const jobs = [job(0), {...job(0),job_id:2,state:"FAILED"}, {...job(0),job_id:4}, job(1)];
  const restored = await recover(jobs,epoch,async id =>
    id===4 ? {job_id:4,files:{}} : id===11 ? result(0,diagnosis()) : result(1,probe(1)));
  assert.deepEqual(restored.entries.map(r=>r.id),[11,12]);
  assert.equal(restored.issues.length,2);
});
