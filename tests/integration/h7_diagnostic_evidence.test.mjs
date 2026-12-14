import { test } from "node:test";
import assert from "node:assert/strict";
import { diagnosticObservation, groundedDiagnosis } from "../../tools/diagnostic_evidence.mjs";

test("reports only the selected node's structured observations", () => {
  const value = {node: "node", provenance: "observed", tcp_status: "connected", elapsed_us: 72, extra: "untrusted"};
  assert.equal(diagnosticObservation("diagnostics__probe", "different", value), null);
  const observation = diagnosticObservation("diagnostics__probe", "node", value);
  assert.deepEqual(observation, {provenance: "observed", tcp_status: "connected", elapsed_us: 72});
  const report = groundedDiagnosis("node", [{tool: "diagnostics__probe", valid: true, observation}]);
  assert.equal(report.tcp.tcp_status, "connected");
  assert.equal(report.metrics, null);
});

test("an absent, rejected or malformed probe remains unknown", () => {
  assert.equal(diagnosticObservation("diagnostics__probe", "node", {
    node: "node", provenance: "observed", tcp_status: "unknown", elapsed_us: 1,
  }), null);
  const report = groundedDiagnosis("node", [{tool: "diagnostics__probe", valid: false,
    observation: {tcp_status: "connected", elapsed_us: 0}}]);
  assert.deepEqual(report.tcp, {tcp_status: "unknown", elapsed_us: null, provenance: null});
});
