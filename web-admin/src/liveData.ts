export type UpstreamCall = {
  name: string; method: string | null; span_id: string; result: string | null;
  submitted: boolean; http_status: number | null; duration_us: number;
};
type Summary = {
  tcp_status?: string; elapsed_us?: number; metrics?: Record<string,number>;
  names?: string[]; tool_count?: number;
};
export type Call = {
  seq: number; protocol: string; method: string | null; tool: string | null; request_id: string | null;
  id_type?: "number" | "string";
  trace_id: string; span_id: string; parent_span_id: string | null; at_ms: number; duration_us: number;
  decision: "ALLOW" | "DENY" | null; decision_tool?: string | null; reason: string | null;
  http_status: number | null; rpc_code: number | null; outcome: string; summary: Summary | null;
  upstreams: UpstreamCall[]; upstreams_omitted: number;
};
export type LivePage = {
  epoch: string; next: number; oldest: number; latest: number; more: boolean;
  capacity: number; reset: boolean; lost: number; dropped: number; calls: Call[];
};
export type LiveFeed = Pick<LivePage, "epoch" | "next" | "capacity" | "oldest" | "latest" | "lost" | "dropped" | "calls">;
export type Pin = {tool:string; approved:string | null; pending:string | null; changed_sections?:string[] | null};
type ToolDefinition = {
  description?: string;
  inputSchema?: {properties?:{node?:{maxLength?:number}}};
};
type Snapshot = {baseline?:{definition:ToolDefinition; digest:string} | null; current:ToolDefinition; current_digest:string};

export function emptyFeed(epoch:string):LiveFeed {
  return {epoch, next:0, capacity:0, oldest:0, latest:0, lost:0, dropped:0, calls:[]};
}

export function cursor(feed:LiveFeed) {
  return "/calls?epoch=" + encodeURIComponent(feed.epoch) + "&after=" + feed.next;
}

// Keep one ordered, bounded window. A reply may never advance a later poll or replace another epoch.
export function updateFeed(feed:LiveFeed, page:LivePage, requested:string):LiveFeed {
  if (requested !== cursor(feed) || page.epoch !== feed.epoch || page.reset) return feed;
  const missed = Math.max(0, page.oldest - feed.next - 1);
  const start = feed.next + missed;
  if (![page.next,page.oldest,page.latest,page.lost,page.capacity,page.dropped].every(n=>Number.isSafeInteger(n) && n>=0) ||
      !page.capacity || page.capacity > 128 || page.latest < feed.latest || page.dropped < feed.dropped ||
      page.oldest !== (page.latest ? Math.max(1,page.latest-page.capacity+1) : 0) ||
      page.lost !== missed || !Array.isArray(page.calls) || page.calls.length > 16 ||
      page.next !== start + page.calls.length || page.next > page.latest ||
      page.more !== (page.next < page.latest) || (page.more && !page.calls.length) ||
      page.calls.some((row,i)=>row.seq !== start+i+1 || !Array.isArray(row.upstreams))) {
    throw new Error("调用记录序号或保留范围异常");
  }
  const {epoch, next, oldest, latest, capacity, dropped} = page;
  return {epoch,next,oldest,latest,capacity,dropped,lost:feed.lost+missed,
    calls:feed.calls.filter(row=>row.seq>=oldest).concat(page.calls)};
}

export function definitionPair(pin:Pin, snapshots:unknown) {
  if (!pin.approved || !pin.pending || !snapshots || typeof snapshots !== "object" ||
      !Object.hasOwn(snapshots,pin.tool)) return null;
  const item = (snapshots as Record<string,Snapshot>)[pin.tool];
  if (!item?.baseline || item.baseline.digest !== pin.approved || item.current_digest !== pin.pending) return null;
  const before = item.baseline.definition;
  const after = item.current;
  const left = before?.inputSchema?.properties?.node?.maxLength;
  const right = after?.inputSchema?.properties?.node?.maxLength;
  const limits = pin.changed_sections?.includes("inputSchema") && Number.isSafeInteger(left) &&
    Number.isSafeInteger(right) && left !== right ? [left,right] : null;
  return {before,after,limits};
}

const outcomes:Record<string,string> = {success:"已完成",denied:"策略拒绝",auth_error:"认证失败",
  tool_error:"工具报错",rpc_error:"RPC 错误",http_error:"HTTP 错误",interrupted:"已中断",unknown:"未确认"};

export function verdict(row:Call) {
  if (row.method === "tools/list" && row.decision === "DENY" && row.outcome === "success") return "目录已过滤";
  if (row.outcome === "success" && row.summary?.tcp_status) {
    const tcp = row.summary.tcp_status;
    if (tcp === "connected") return "TCP 已连接";
    if (tcp === "timeout") return "TCP 超时";
    if (tcp === "unreachable") return "TCP 不可达";
  }
  return Object.hasOwn(outcomes,row.outcome) ? outcomes[row.outcome] : "未确认";
}

export function decision(row:Call) {
  if (row.outcome === "auth_error") return "认证失败";
  if (row.decision === "DENY" && row.method === "tools/list") return "目录包含拒绝项";
  if (row.decision === "DENY") return "拒绝";
  if (row.decision === "ALLOW") return "允许";
  return "未观测到决定";
}

export function tone(row:Call) {
  if (row.outcome !== "success") return row.outcome === "unknown" ? "neutral" : "error";
  if (row.decision === "DENY" || (row.summary?.tcp_status && row.summary.tcp_status !== "connected")) return "warning";
  return "success";
}
