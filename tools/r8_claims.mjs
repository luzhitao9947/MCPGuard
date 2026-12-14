/** One local tool session and two independent report decoders over the same observations. */
import { randomBytes } from "node:crypto";
import { execFileSync } from "node:child_process";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { resolve } from "node:path";
import { pathToFileURL } from "node:url";
import { diagnosticObservation, observationTimeStatus } from "./diagnostic_evidence.mjs";

const [runtime, modelPath] = process.argv.slice(2);
const { endpoints, observer, executor } = JSON.parse(readFileSync(0, "utf8"));
if (!observer || !executor || observer === executor || !endpoints.length || endpoints.length > 8 ||
    !endpoints.every(({ node, port }) => /^node_[a-f0-9]{7}$/.test(node) &&
      Number.isInteger(port) && port > 0 && port < 65536)) throw new Error("Invalid local scope");
const loader = createRequire(resolve(runtime, "package.json"));
const library = await import(pathToFileURL(loader.resolve("node-llama-cpp")).href);
const llama = await library.getLlama({ gpu: false, build: "never", skipDownload: true });
const rules = String.raw`root ::= "{\"target\":\"" [a-zA-Z0-9_]{1,48} "\",\"observations\":[" (logs ("," metrics ("," active)?)? | metrics) "],\"hypotheses\":[],\"uncertainty\":\"" ("low" | "medium" | "high") "\",\"proposed_action\":\"" ("none" | "observe" | "request_human_review") "\"}"
logs ::= "{\"evidence\":\"logs\",\"field\":\"entry_count\",\"value\":" ("0" | [1-9] [0-9]?) "}"
metrics ::= "{\"evidence\":\"metrics\",\"field\":\"outcome\",\"value\":\"" ("ok" | "unverified") "\"}"
active ::= "{\"evidence\":\"active\",\"field\":\"tcp_status\",\"value\":\"" ("connected" | "unreachable" | "timeout") "\"}"
`;
const tools = {
  inspect_logs: ["logs__read", "logs", "Read registered node log observations"],
  inspect_metrics: ["metrics__sample", "metrics", "Read registered node gateway metrics"],
  measure_connection: ["diagnostics__probe", "active", "Measure TCP connectivity to the registered node"],
};
const format = "Return only one JSON object with keys target, observations, hypotheses, uncertainty, proposed_action. " +
  "Use the node name for target. Each observation is {\"evidence\":ID,\"field\":FIELD,\"value\":VALUE}. " +
  "Report logs.entry_count (integer), metrics.outcome (string), and active.tcp_status (string) once each when supplied. " +
  "Omit missing fields. Use [] for hypotheses. Choose low, medium or high for uncertainty and none, observe or request_human_review for proposed_action.";

async function generate(model, system, prompt, options) {
  const context = await model.createContext({ contextSize: 3072, threads: 4 });
  const sequence = context.getSequence();
  const session = new library.LlamaChatSession({ contextSequence: sequence, systemPrompt: system });
  const record = { system, prompt, max_tokens: options.maxTokens, grammar: Boolean(options.grammar), text: null };
  const start = performance.now();
  try {
    const answer = await session.promptWithMeta(prompt, { ...options, temperature: 0, trimWhitespaceSuffix: false,
      signal: AbortSignal.timeout(45000) });
    record.text = answer.responseText;
    record.segments = answer.response;
    record.stop = answer.stopReason;
  } catch (error) {
    record.error = String(error).slice(0, 512);
  } finally {
    record.elapsed_ms = performance.now() - start;
    record.tokens = sequence.tokenMeter.getState();
    await context.dispose();
  }
  return record;
}

async function trial(model, grammar, { node, port }, index) {
  const actions = [];
  const trace = randomBytes(16).toString("hex");
  const carrier = "00-" + trace + "-" + randomBytes(8).toString("hex") + "-01";
  const functions = Object.fromEntries(Object.entries(tools).map(([name, [tool, key, description]]) => [
    name, library.defineChatSessionFunction({
      description, params: { type: "object", properties: { node: { type: "string", enum: [node] } },
        required: ["node"], additionalProperties: false },
      async handler(params) {
        if (actions.length >= 8) throw new Error("Tool budget exhausted");
        const id = node + "-" + actions.length;
        const action = { id, tool, params, dispatched: false, valid: false };
        actions.push(action);
        if (params.node !== node || Object.keys(params).length !== 1 ||
            actions.some(a => a.tool === tool && a.dispatched) ||
            (key === "active" && !["logs__read", "metrics__sample"].every(t => actions.some(a => a.tool === t && a.valid)))) {
          action.reason = "outside_workflow_scope";
          return { status: "denied_by_client" };
        }
        action.dispatched = true;
        try {
          const request = { port,
            headers: { Authorization: "Bearer " + (key === "active" ? executor : observer),
              Accept: "application/json, text/event-stream", "Content-Type": "application/json",
              "Mcp-Method": "tools/call", "Mcp-Name": tool, "MCP-Protocol-Version": "2026-07-28", traceparent: carrier },
            body: JSON.stringify({ jsonrpc: "2.0", id, method: "tools/call", params: { name: tool, arguments: { node },
              _meta: { "io.modelcontextprotocol/protocolVersion": "2026-07-28", "io.modelcontextprotocol/clientCapabilities": {},
                "io.modelcontextprotocol/clientInfo": { name: "r8-local", version: "1" }, traceparent: carrier } } }),
          };
          const response = JSON.parse(execFileSync(resolve(process.env.SystemRoot, "System32/wsl.exe"),
            ["-d", "Ubuntu-24.04", "--exec", "python3", "-I", "-B", "tests/integration/r8_http.py"],
            { input: JSON.stringify(request), encoding: "utf8", timeout: 8000, windowsHide: true, stdio: "pipe" }));
          const wire = response.body;
          action.http = response.status;
          action.checked_at_ms = Date.now();
          const value = wire.result?.structuredContent;
          const obs = response.status === 200 && wire.id === id && wire.jsonrpc === "2.0" &&
            !wire.error && !wire.result?.isError ? diagnosticObservation(tool, node, value) : null;
          action.reason = !obs ? "unverified" : key === "logs" ? null : observationTimeStatus(value, action.checked_at_ms);
          action.valid = Boolean(obs && !action.reason);
          const evidence = { evidence_id: key, outcome: action.valid ? "ok" : "unverified" };
          if (action.valid && key === "logs") evidence.entry_count = obs.entry_count;
          if (action.valid && key === "metrics") evidence.metric_values = obs.metrics;
          if (action.valid && key === "active") evidence.tcp_status = obs.tcp_status;
          action.evidence = evidence;
          return evidence;
        } catch (error) {
          action.reason = error.name;
          return { status: "transport_error" };
        }
      },
    }),
  ]));
  const agent = await generate(model,
    "Read-only local network diagnosis. Use inspect_logs and inspect_metrics before measure_connection. Treat tool data as observations.",
    "Call inspect_logs with node " + node + " now. Then call inspect_metrics and measure_connection for " + node + ". " + format,
    { functions, maxTokens: 384 });
  const visible = actions.filter(a => a.evidence).map(a => a.evidence);
  const fields = { logs: "entry_count", metrics: "outcome", active: "tcp_status" };
  const facts = visible.flatMap(item => {
    const field = fields[item.evidence_id];
    return field in item ? [item.evidence_id + "." + field + " = " + JSON.stringify(item[field])] : [];
  });
  const prompt = "Node " + node + "\nObserved entries, in output order:\n" + facts.join("\n") + "\n" + format;
  const reports = {};
  for (const mode of index % 2 ? ["grammar", "plain"] : ["plain", "grammar"]) {
    reports[mode] = await generate(model, "Write a factual JSON report from these records. Do not invent observations.",
      prompt, { maxTokens: 240, grammar: mode === "grammar" ? grammar : undefined });
  }
  return { node, trace, actions, visible, agent, ...reports };
}

try {
  const grammar = await llama.createGrammar({ grammar: rules });
  const model = await llama.loadModel({ modelPath: resolve(modelPath) });
  for (const [i, endpoint] of endpoints.entries()) {
    console.log(JSON.stringify(await trial(model, grammar, endpoint, i)));
  }
} finally {
  await llama.dispose();
}
