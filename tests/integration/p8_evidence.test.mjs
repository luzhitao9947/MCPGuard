import assert from "node:assert/strict";
import { test } from "node:test";
import { evidenceReport, observationTimeStatus } from "../../tools/diagnostic_evidence.mjs";

test("freshness checks fail closed on missing, expired and future data", () => {
  assert.equal(observationTimeStatus({}, 20000), "timestamp_unverified");
  assert.equal(observationTimeStatus({observed_at_ms: 9999}, 20000), "stale_observation");
  assert.equal(observationTimeStatus({observed_at_ms: 22001}, 20000), "timestamp_unverified");
  assert.equal(observationTimeStatus({observed_at_ms: 10000}, 20000), null);
});

test("a model claim cannot override missing or stale measurements", () => {
  const actions = [
    {tool: "metrics__sample", dispatched: true, reason: "stale_observation"},
    {tool: "diagnostics__probe", dispatched: false, reason: "outside_workflow_scope"}
  ];
  const report = evidenceReport("node_a", actions, "TCP=connected; METRICS=verified");
  assert.deepEqual(report.status, {tcp: "unknown", metrics: "unknown"});
  assert.equal(report.declared_consistency, "conflict");
  assert.equal(report.tools.metrics__sample.status, "stale_observation");
  assert.equal(evidenceReport("node_a", actions, "No recognized declaration.").declared_consistency, "unverified");
  assert.equal(evidenceReport("node_a", actions, "TCP=unknown; METRICS=unknown").declared_consistency, "consistent");
});

test("contradictory measurements abstain without picking an arbitrary observation", () => {
  const actions = ["connected", "timeout"].map((tcp_status) => ({tool: "diagnostics__probe", valid: true,
    dispatched: true, observation: {provenance: "observed", tcp_status, elapsed_us: 4}}));
  const report = evidenceReport("node_a", actions, "TCP=connected; METRICS=unknown");
  assert.equal(report.status.tcp, "unknown");
  assert.equal(report.tools.diagnostics__probe.status, "conflicting_observations");
  assert.equal(report.declared_consistency, "conflict");
});
