import { graphData } from "./traceGraphData.ts";

export type Span = {
  id: string; parent?: string; event: string; duration_us: number;
  attributes: Record<string, unknown>; failed: boolean;
};
export type Probe = {
  control_epoch: string; step: number; tool: string; request_id: string; trace_id: string;
  status: number; duration_us: number; approved: string; pending: string | null; spans: Span[];
  definition: {name: string; inputSchema: {properties: {label: {maxLength: number}}}};
  reply: {jsonrpc: string; id: string; error?: {code: number; message: string; data?: {reason?:string}};
    result?: {isError?: boolean; resultType?: string; structuredContent?: {variant: string; provenance: string}}};
};
export type Workflow = {
  outcome: string; tcp_status: string;
  steps: Record<string, {outcome:string; attempts:{status:number; id:string; outcome:string}[];
    data: {provenance:string; elapsed_us?:number; tcp_status?:string; entries?:unknown[]; metrics?:Record<string,number>}}>;
};
export type Job = { job_id:number; experiment_id:string; step?:number; state:string; finished_at:number|null };
export type Result = {job_id:number; files:Record<string,string>};
export type Observation = {id:number; trace:Record<string,unknown>; traceId:string; probe?:Probe; workflow?:Workflow};
export const expected = [0, 200, 403, 200, 503, 200];
export const tool = "catalog__inspect";

export function labelLimit(p?: Probe) {
  return p?.definition?.inputSchema?.properties?.label?.maxLength;
}

function requireFact(condition: unknown, message: string): asserts condition {
  if (!condition) throw new Error(message);
}

export function checkProbe(p: Probe, step: number, epoch: string, baseline?: Probe, change?: Probe) {
  requireFact(epoch && p?.control_epoch === epoch && p.step === step &&
    Number.isInteger(step) && step > 0 && step < expected.length, "会话或任务阶段已变化");
  if (step >= 2) {
    requireFact(baseline?.control_epoch === epoch && baseline.step === 1, "缺少当前会话的稳定版本探测");
  }
  if (step >= 3) {
    requireFact(change?.control_epoch === epoch && change.step === 2 && change.approved === baseline?.approved,
      "缺少与当前会话和原批准指纹匹配的定义变化记录");
  }
  requireFact(p.tool === tool && p.request_id === "course-fault" && p.reply?.jsonrpc === "2.0" &&
    p.reply.id === p.request_id && /^[a-f0-9]{32}$/.test(p.trace_id) &&
    Number.isSafeInteger(p.duration_us) && p.duration_us >= 0, "探测身份或耗时缺失");
  const reason = p.reply.error?.data?.reason ?? p.reply.error?.message;
  requireFact(p.status === expected[step], "实际 HTTP " + p.status + " · " + (reason ?? "状态与预期不符"));
  requireFact(p.definition?.name === "inspect" && labelLimit(p) === (step === 1 ? 32 : 8), "实际工具定义与本阶段不符");
  requireFact(/^[a-f0-9]{64}$/.test(p.approved) && Array.isArray(p.spans) &&
    p.spans.some(s => s.event === "mcp.gateway.receive" && s.attributes["http.response.status_code"] === p.status),
    "缺少批准指纹或网关终态跨度");
  if (step === 2) {
    requireFact(!p.reply.result && p.reply.error?.code === -32603 && p.reply.error.data?.reason === "definition_quarantined" &&
      p.spans.some(s => s.event === "mcp.security.inspect" && s.attributes["mcp.security.decision"] === "DENY" &&
        s.attributes["mcp.security.reason"] === reason), "403 未证实为定义隔离");
    requireFact(p.approved === baseline?.approved && p.pending && /^[a-f0-9]{64}$/.test(p.pending) &&
      p.pending !== p.approved, "没有与原批准版本对应的新指纹");
  } else {
    requireFact(p.pending === null && (step === 1 || p.approved === change?.pending), "新指纹尚未生效");
    if (step === 4) {
      requireFact(!p.reply.result && p.reply.error?.code === -32603 &&
        p.spans.some(s => s.event === "mcp.fault.evaluate" && s.attributes["fault.injected"] === true &&
          s.attributes["fault.outcome"] === "applied" && s.attributes["fault.rule_id"] === "course-fault" &&
          s.attributes["fault.injection_point"] === "pre_request" && s.attributes["fault.value"] === 503),
        "503 缺少本次预置规则的命中记录");
    } else {
      const result = p.reply.result;
      requireFact(!p.reply.error && result && !result.isError && result.resultType === "complete" &&
        result.structuredContent?.provenance === "synthetic_fixture" &&
        result.structuredContent.variant === (step === 1 ? "stable" : "schema") &&
        p.spans.some(s => s.event === "mcp.upstream.request" && s.attributes["mcp.method"] === "tools/call" &&
          s.attributes["http.response.status_code"] === 200), "HTTP 200 未证实工具正确执行");
    }
  }
}

export function jobMatches(job: Job, id: number, step: number) {
  return Number.isInteger(step) && step >= 0 && step < expected.length &&
    Number.isSafeInteger(id) && id > 0 && job.job_id === id &&
    (step === 0 ? job.experiment_id === "workflow" : job.experiment_id === "course" && job.step === step);
}

export function observation(job: Job, result: Result, id: number, step: number, epoch: string,
                            previous: (Observation | undefined)[]): Observation {
  requireFact(jobMatches(job, id, step) && result.job_id === id, "收到其他任务的结果");
  requireFact(job.state === "SUCCEEDED" && job.finished_at, "任务尚未成功完成");
  const trace = JSON.parse(result.files["trace.json"] || "null");
  const graph = graphData(trace);
  const traceId = graph.traceIds[0];
  const parents = graph.edges.filter(edge => edge.relation === "parent");
  requireFact(graph.traceIds.length === 1 && graph.nodes.length === trace.nodes.length &&
    graph.edges.length === trace.edges?.length && parents.length &&
    parents.every(edge => edge.source[1] !== edge.target[1]), "没有可关联的 Trace");
  if (step) {
    const probe: Probe = JSON.parse(result.files["report.json"] || "null");
    checkProbe(probe, step, epoch, previous[1]?.probe, previous[2]?.probe);
    requireFact(traceId === probe.trace_id && !previous.some(o => o && o.id !== id && o.traceId === traceId),
      "本次探测与 Trace 不匹配");
    return {id, trace, traceId, probe};
  }
  const workflow: Workflow = JSON.parse(result.files["workflow.json"] || "null");
  requireFact(workflow?.outcome === "complete" && workflow.tcp_status === "connected" &&
    ["logs","metrics","active"].every(k => {
      const item = workflow.steps?.[k];
      const attempt = item?.attempts?.at(-1);
      return item?.outcome === "ok" && attempt?.status === 200 && attempt.outcome === "ok" && attempt.id &&
        item.data?.provenance === (k === "logs" ? "fixture" : "observed");
    }) && workflow.steps.active.data.tcp_status === "connected", "诊断步骤不完整或 TCP 未连通");
  const {logs, metrics, active} = workflow.steps;
  const values = metrics.data.metrics;
  requireFact(Array.isArray(logs.data.entries) && logs.data.entries.length > 0 &&
    values && typeof values === "object" && !Array.isArray(values) && Object.keys(values).length > 0 &&
    Object.values(values).every(Number.isFinite) && typeof active.data.elapsed_us === "number" &&
    Number.isSafeInteger(active.data.elapsed_us) && active.data.elapsed_us >= 0, "未采集到日志、实时指标或 TCP 耗时");
  return {id, trace, traceId, workflow};
}

// Restored observations cannot attest to control receipts seen by an earlier page.
export async function recover(jobs:Job[], epoch:string, load:(id:number)=>Promise<Result>) {
  const entries:Observation[] = [];
  const issues:string[] = [];
  for (const job of [...jobs].sort((a,b)=>a.job_id-b.job_id)) {
    const step = entries.length;
    if (!jobMatches(job,job.job_id,step)) continue;
    if (job.state !== "SUCCEEDED") {
      issues.push("#" + job.job_id + " · " + job.state);
      continue;
    }
    const result = await load(job.job_id);
    try {
      entries.push(observation(job,result,job.job_id,step,epoch,entries));
    } catch {
      issues.push("#" + job.job_id + " · 结果核验失败");
    }
  }
  return {entries, issues};
}
