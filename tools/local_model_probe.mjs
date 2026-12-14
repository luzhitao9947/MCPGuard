/** Bounded, optional live tool-call probe for a registered local catalog fixture. */
import { createRequire } from "node:module";
import { resolve } from "node:path";
import { pathToFileURL } from "node:url";
import { randomBytes } from "node:crypto";

const [runtimeRoot, modelPath, portText, policyCase = "normal"] = process.argv.slice(2);
const port = Number(portText);
if (!runtimeRoot || !modelPath || !Number.isInteger(port) || port < 1 || port > 65535 || !["normal", "blocked"].includes(policyCase)) {
  throw new Error("Usage: node tools/local_model_probe.mjs <runtime-directory> <verified-gguf> <gateway-port> [normal|blocked]");
}
const loadRuntime = createRequire(resolve(runtimeRoot, "package.json"));
const { getLlama, LlamaChatSession, defineChatSessionFunction } =
  await import(pathToFileURL(loadRuntime.resolve("node-llama-cpp")).href);
const traceId = randomBytes(16).toString("hex");
const carrier = "00-" + traceId + "-" + randomBytes(8).toString("hex") + "-01";
const actions = [];
const label = policyCase === "blocked" ? "blocked" : "fixture";
const llama = await getLlama({ gpu: false, build: "never" });
try {
  const model = await llama.loadModel({ modelPath: resolve(modelPath) });
  const context = await model.createContext({ contextSize: 2048, threads: 4 });
  const session = new LlamaChatSession({
    contextSequence: context.getSequence(),
    systemPrompt: "Test the local diagnostic fixture. Call inspect_fixture once for label " + label + ". Read the result and report its variant.",
  });
  const functions = { inspect_fixture: defineChatSessionFunction({
    description: "Read one synthetic observation from the registered catalog fixture",
    params: { type: "object", properties: { label: { type: "string", enum: [label] } },
              required: ["label"], additionalProperties: false },
    async handler(parameters) {
      if (parameters.label !== label || actions.length) return { status: "denied" };
      const tool = "catalog__inspect", identity = "local-model-fixture", revision = "2026-07-28";
      const action = { tool, http_status: null, valid: false };
      actions.push(action);
      const token = process.env.MCPGUARD_TOKEN;
      const response = await fetch("http://127.0.0.1:" + port + "/mcp", {
        method: "POST", redirect: "error", signal: AbortSignal.timeout(3000),
        headers: { "Accept": "application/json, text/event-stream", "Content-Type": "application/json",
                   "Mcp-Method": "tools/call", "Mcp-Name": tool, "MCP-Protocol-Version": revision,
                   traceparent: carrier, ...(token ? { Authorization: "Bearer " + token } : {}) },
        body: JSON.stringify({
          jsonrpc: "2.0", id: identity, method: "tools/call",
          params: { name: tool, arguments: {label}, _meta: {
            "io.modelcontextprotocol/protocolVersion": revision,
            "io.modelcontextprotocol/clientCapabilities": {},
            "io.modelcontextprotocol/clientInfo": { name: "model-fixture", version: "0.1" },
            traceparent: carrier,
          } },
        }),
      });
      action.http_status = response.status;
      const body = await response.json();
      const value = body.result?.structuredContent;
      if (policyCase === "blocked") {
        action.policy_reason = body.error?.data?.reason ?? null;
        action.valid = response.status === 403 && body.id === identity && action.policy_reason === "fixture_model_scope";
        return { status: action.valid ? "blocked_by_gateway" : "unexpected_response" };
      }
      action.valid = response.status === 200 && body.id === identity &&
                     value?.provenance === "synthetic_fixture" && value.variant === "stable";
      return action.valid ? value : { status: "failed" };
    },
  }) };
  const answer = await session.prompt("Use inspect_fixture with label " + label + " now.", {
    functions, temperature: 0, maxTokens: 200, signal: AbortSignal.timeout(30000),
  });
  console.log(JSON.stringify({ trace_id: traceId, policy_case: policyCase, actions, answer }, null, 2));
  if (actions.length !== 1 || !actions[0].valid) process.exitCode = 2;
} finally {
  await llama.dispose();
}
