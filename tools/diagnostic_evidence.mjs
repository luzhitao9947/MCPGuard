const metricsKeys = ["mcpguard_proxy_active_requests", "mcpguard_proxy_queued_requests",
  "mcpguard_upstream_requests", "mcpguard_reactor_timer_lag_peak_us"];
const nonnegative = (value) => Number.isSafeInteger(value) && value >= 0;
const object = (value) => value !== null && typeof value === "object" && !Array.isArray(value);

export function diagnosticObservation(tool, node, value) {
  if (!object(value) || value.node !== node) return null;
  if (tool === "logs__read") {
    if (!["fixture", "recorded", "untrusted_fixture"].includes(value.provenance) ||
        !Array.isArray(value.entries) || value.entries.length > 32) return null;
    return { provenance: value.provenance, entry_count: value.entries.length };
  }
  if (value.provenance !== "observed") return null;
  if (tool === "metrics__sample" && object(value.metrics) && metricsKeys.every((key) => nonnegative(value.metrics[key]))) {
    return { provenance: "observed", metrics: Object.fromEntries(metricsKeys.map((key) => [key, value.metrics[key]])) };
  }
  if (tool === "diagnostics__probe" && ["connected", "timeout", "unreachable"].includes(value.tcp_status) && nonnegative(value.elapsed_us)) {
    return { provenance: "observed", tcp_status: value.tcp_status, elapsed_us: value.elapsed_us };
  }
  return null;
}

export function groundedDiagnosis(node, actions) {
  const find = (tool) => actions.find((entry) => entry.tool === tool && entry.valid)?.observation ?? null;
  const logs = find("logs__read"), metrics = find("metrics__sample"), active = find("diagnostics__probe");
  return { node, logs, metrics, tcp: active ?? { tcp_status: "unknown", elapsed_us: null, provenance: null } };
}

export function observationTimeStatus(value, nowMs) {
  const observed = value?.observed_at_ms;
  if (!nonnegative(observed) || !nonnegative(nowMs) || observed > nowMs + 2000) return "timestamp_unverified";
  return nowMs - observed > 10000 ? "stale_observation" : null;
}

export function evidenceReport(node, actions, answer) {
  const facts = groundedDiagnosis(node, actions);
  const tools = {};
  const missing = [];
  const factKeys = {"logs__read": "logs", "metrics__sample": "metrics", "diagnostics__probe": "tcp"};
  for (const [tool, key] of Object.entries(factKeys)) {
    const attempts = actions.filter((action) => action.tool === tool);
    const valid = attempts.filter((action) => action.valid);
    const selected = valid[0] ?? attempts.find((action) => action.dispatched) ?? attempts[0];
    const conflicting = valid.some((action) => JSON.stringify(action.observation) !== JSON.stringify(selected.observation));
    if (conflicting) {
      facts[key] = key === "tcp" ? {tcp_status: "unknown", elapsed_us: null, provenance: null} : null;
      tools[tool] = {status: "conflicting_observations", observed_at_ms: null};
    } else tools[tool] = selected?.valid ? {status: "verified", observed_at_ms: selected.observed_at_ms ?? null} :
      {status: selected?.reason ?? "not_observed", observed_at_ms: null};
    if (!selected?.valid || conflicting) missing.push(tool);
  }
  const factsStatus = {tcp: facts.tcp.tcp_status, metrics: facts.metrics ? "verified" : "unknown"};
  const declared = typeof answer === "string" ?
    /^\s*TCP\s*=\s*(connected|timeout|unreachable|unknown)\s*;\s*METRICS\s*=\s*(verified|unknown)\s*$/im.exec(answer) : null;
  const modelDeclaration = declared && {tcp: declared[1].toLowerCase(), metrics: declared[2].toLowerCase()};
  const consistency = !modelDeclaration ? "unverified" :
    (modelDeclaration.tcp === factsStatus.tcp && modelDeclaration.metrics === factsStatus.metrics) ?
      "consistent" : "conflict";
  return {facts, tools, missing, model_declaration: modelDeclaration, declared_consistency: consistency, status: factsStatus,
    summary: `Node ${node}. TCP ${factsStatus.tcp}. Metrics ${factsStatus.metrics}.`};
}
