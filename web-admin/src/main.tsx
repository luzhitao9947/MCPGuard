import { useEffect, useRef, useState, type FormEvent } from "react";
import { createRoot } from "react-dom/client";
import * as echarts from "echarts/core";
import { BarChart } from "echarts/charts";
import { GridComponent, TooltipComponent } from "echarts/components";
import { CanvasRenderer } from "echarts/renderers";
import { TraceGraph } from "./TraceGraph";
import { Experiments } from "./Experiments";
import { Scene, Mark, Icon } from "./Scene";
import { LiveCalls, Pending } from "./LiveCalls";
import { Landscape } from "./Landscape";
import "./landscape.css";
import { approvalEvidence, readPins, type Pin, type PinRead } from "./liveData";
export type { Pin } from "./liveData";
import { auditOutcome, controlBusy, receiptMessage, receiptOutcome, type ControlView, type Receipt } from "./controlReceipt";

echarts.use([BarChart, GridComponent, TooltipComponent, CanvasRenderer]);

type Tool = { name: string; revoked: boolean };
type Upstream = { id: string; port: number; last_status: number; circuit: number; tools: Tool[] };
export type State = ControlView & {
  role: "administrator" | "reader"; config_version: string; policy_version: string;
  catalog_version: string; fault_rule_version: string; faults_stopped: boolean;
  revoked_tools: number; upstreams: Upstream[]; evidence_available?: boolean;
  live_calls?: boolean; instance_id?: string; experiments_available?: boolean;
};
export type Journal = { seq: number; ticket: number; operation: string; actor: string; outcome: string; outcome_scope?: string; recorded_at: string };
type Evidence = { workflow: Record<string, unknown>; trace: Record<string, unknown>; experiments: Record<string, unknown> };
type Metrics = Record<string, number>;
const actions = [
  { path: "/reload", name: "发布候选配置" },
  { path: "/rollback", name: "回滚配置" },
  { path: "/revoke", name: "提交撤销" },
  { path: "/faults/stop", name: "停止故障注入" },
] as const;
const names: Record<string, string> = { approve: "批准指纹", reload: "发布配置", rollback: "回滚", revoke: "撤销工具", stop_faults: "停止故障",
  experiment_run: "启动实验", experiment_cancel: "取消实验" };
const states = ["关闭", "打开", "半开"];

async function getData(path: string, token: string, method = "GET", payload?: object, abort?: AbortSignal) {
  const headers: Record<string, string> = { Authorization: "Bearer " + token };
  if (payload) headers["Content-Type"] = "application/json";
  const timeout = AbortSignal.timeout(6000);
  const reply = await fetch(path, { method, headers, cache: "no-store", signal: abort ? AbortSignal.any([abort,timeout]) : timeout,
    body: payload ? JSON.stringify(payload) : undefined });
  if (!reply.ok) throw new Error(({401:"令牌无效",403:"权限不足",404:"入口未启用",409:"上一项操作仍在处理"} as Record<number, string>)[reply.status] ?? "请求失败");
  return reply;
}

function parseMetrics(payload: string): Metrics {
  return Object.fromEntries(payload.split("\n").flatMap((line) => {
    const result = /^(mcpguard_[a-z0-9_]+) ([0-9]+)$/.exec(line);
    return result ? [[result[1], Number(result[2])]] : [];
  }));
}

function Latency({ metrics }: { metrics: Metrics }) {
  const container = useRef<HTMLDivElement>(null);
  const chart = useRef<echarts.EChartsType | null>(null);
  useEffect(() => {
    if (!container.current) return;
    const surface = echarts.init(container.current, undefined, { renderer: "canvas" });
    chart.current = surface;
    const observer = new ResizeObserver(() => surface.resize());
    observer.observe(container.current);
    return () => { observer.disconnect(); surface.dispose(); chart.current = null; };
  }, []);
  useEffect(() => {
    function average(series: string) {
      return (metrics[series + "_sum"] ?? 0) / Math.max(1, metrics[series + "_count"] ?? 0) / 1000;
    }
    chart.current?.setOption({
      grid: { left: 52, right: 20, top: 20, bottom: 28 },
      tooltip: { trigger: "axis" },
      xAxis: { type: "category", data: ["代理请求", "上游传输", "排队"], axisLabel: { color: "#66758a" } },
      yAxis: { type: "value", name: "ms", nameTextStyle: { color: "#66758a" }, splitLine: { lineStyle: { color: "#e9eef4" } } },
      series: [{ name: "平均耗时", type: "bar", data: ["request", "upstream", "queue"].map(
        (name) => average("mcpguard_" + name + "_duration_us")), barMaxWidth: 62,
        itemStyle: { color: "#116c68", borderRadius: [5, 5, 0, 0] } }],
    });
  }, [metrics]);
  return <div className="chart" ref={container} role="img" aria-label="代理请求、上游传输和排队的平均耗时"/>;
}

function App() {
  const [input, setInput] = useState("");
  const [token, setToken] = useState("");
  const [state, setState] = useState<State | null>(null);
  const [audit, setAudit] = useState<Journal[]>([]);
  const [pinRead, setPinRead] = useState<PinRead>({kind:"loading"});
  const pins = pinRead.kind === "ready" ? pinRead.rows : null;
  const [evidenceRequest, setEvidenceRequest] = useState(0);
  const [evidence, setEvidence] = useState<Evidence | null>(null);
  const [traceOpen, setTraceOpen] = useState(false);
  const [metrics, setMetrics] = useState<Metrics | null>(null);
  const [status, setStatus] = useState("");
  const [pending, setPending] = useState<(Receipt & { path:string }) | null>(null);
  const [sending, setSending] = useState(false);
  const [course, setCourse] = useState<boolean | null>(null);
  const [route, setRoute] = useState(location.hash);
  const [updated, setUpdated] = useState("");
  const [connectionError, setConnectionError] = useState("");
  const [sceneBusy, setSceneBusy] = useState(false);
  const [connecting, setConnecting] = useState(false);
  const lastPoll = useRef(0);
  const session = useRef(0);
  const epoch = useRef<string>();
  const showLive = state?.live_calls && (!route || route === "#live");
  const showScene = course && ((!route && !showLive) || route === "#scene");

  useEffect(() => {
    function navigate() { setRoute(location.hash); }
    window.addEventListener("hashchange", navigate);
    return () => window.removeEventListener("hashchange", navigate);
  }, []);
  useEffect(() => {
    if (state && !showLive && !showScene && route) document.getElementById(route.slice(1))?.scrollIntoView();
    else window.scrollTo(0, 0);
  }, [route, showLive, showScene, !!state]);

  useEffect(() => {
    if (!token) return;
    let closed = false;
    const controller = new AbortController();
    const read = (path:string) => getData(path,token,"GET",undefined,controller.signal);
    let timer: ReturnType<typeof setTimeout>;
    async function refresh() {
      const poll = ++lastPoll.current;
      try {
        const [current, journal, stats, pins] = await Promise.all([
          read("/state").then((reply) => reply.json() as Promise<State>),
          read("/audit").then((reply) => reply.json() as Promise<Journal[]>),
          read("/metrics").then((reply) => reply.text()).then(parseMetrics).catch(() => null),
          read("/pins").then(readPins).catch(():PinRead => ({kind:"unavailable"})),
        ]);
        if (!closed) {
          if (epoch.current && epoch.current !== current.control_epoch) {
            changeSession("");
            setStatus("网关控制会话已更换，请重新连接。");
            return;
          }
          epoch.current = current.control_epoch;
          setConnecting(false); setConnectionError(""); setUpdated(new Date().toLocaleTimeString("zh-CN", {hour12:false}));
          setState({...current, poll}); setAudit(journal); setMetrics(stats); setPinRead(pins);
        }
      } catch (error) {
        if (!closed) {
          if (!epoch.current || (error instanceof Error && error.message === "令牌无效")) {
            changeSession("");
            setStatus(error instanceof Error && error.message === "令牌无效" ? error.message : "无法连接管理端口，请检查服务后重试。");
            return;
          }
          setPinRead({kind:"unavailable"});
          setConnectionError("连接中断 · 已暂停操作，保留下方最后一次读数。正在尝试重连。");
        }
      }
      if (!closed) timer = setTimeout(refresh, 1300);
    }
    void refresh();
    return () => { closed = true; controller.abort(); clearTimeout(timer); };
  }, [token,evidenceRequest]);

  useEffect(() => {
    if (!token || !state || state.evidence_available === false) return;
    const controller = new AbortController();
    void getData("/evidence", token, "GET", undefined, controller.signal)
      .then(reply => reply.json()).then(record => {
        if (!controller.signal.aborted) setEvidence(record);
      }).catch(() => { if (!controller.signal.aborted) setEvidence(null); });
    return () => controller.abort();
  }, [token, state?.control_epoch, state?.evidence_available, evidenceRequest]);

  function retryEvidence() {
    setPinRead({kind:"loading"}); setEvidence(null);
    setEvidenceRequest(value=>value+1);
  }

  useEffect(() => {
    if (!pending || !state) return;
    const outcome = receiptOutcome(pending, state);
    if (outcome === "waiting") return;
    const applied = outcome === "applied" && pending.path === "/approve" && state.live_calls;
    setStatus("票号 #" + pending.ticket + " · " + receiptMessage(outcome) +
      (applied ? "。请在 ZCode 重新发现工具并发起新请求，原请求不会自动重试。" : ""));
    setPending(null);
  }, [state, pending]);

  useEffect(() => {
    if (!pending) return;
    const timeout = setTimeout(() => {
      setStatus("票号 #" + pending.ticket + " · " + receiptMessage("unconfirmed"));
      setPending(null);
    },15000);
    return () => clearTimeout(timeout);
  }, [pending]);

  function changeSession(value: string) {
    session.current++;
    epoch.current = undefined;
    setUpdated(""); setConnectionError(""); setCourse(null); setSceneBusy(false); setConnecting(!!value);
    setToken(value); setState(null); setStatus(""); setPending(null); setSending(false);
    setAudit([]); setMetrics(null); setPinRead({kind:"loading"}); setEvidence(null);
  }

  function connect(event: FormEvent) {
    event.preventDefault();
    if (input.trim() && !connecting) { changeSession(input.trim()); setInput(""); }
  }

  async function submitControl(path: string, payload?: object): Promise<Receipt> {
    const reply = await getData(path, token, "POST", payload);
    const receipt = await reply.json() as Receipt;
    if (reply.status !== 202 || !Number.isSafeInteger(receipt.ticket) || receipt.ticket < 1) {
      throw new Error("无有效操作收据，请核对当前状态");
    }
    return {...receipt, afterPoll: lastPoll.current};
  }

  async function operate(path: string, payload?: object) {
    const generation = session.current;
    setSending(true);
    setStatus("");
    try {
      const operation = await submitControl(path, payload);
      if (generation !== session.current) return;
      setPending({...operation,path});
      setStatus("已受理 #" + operation.ticket + " · 等待网关应用");
    } catch (error) {
      if (generation === session.current) setStatus(error instanceof Error ? error.message : "操作失败");
    } finally { if (generation === session.current) setSending(false); }
  }

  if (!state) return <div className="entry"><Landscape/><section className="login">
    <Mark/><h1>连接管理端口</h1><p>请使用管理员或只读令牌，不使用数据面令牌。</p>
    <form onSubmit={connect}><label htmlFor="token">管理令牌</label><input id="token" type="password" placeholder="粘贴本次会话令牌" autoComplete="off" value={input} onChange={(event) => setInput(event.target.value)} required/>
      <button disabled={connecting}>{connecting ? "正在连接…" : "连接"} <Icon name="arrow"/></button></form>
    {status && <p className="error" role="alert">{status}</p>}<small>仅限本机 · 令牌仅保留在当前页面</small></section></div>;
  const definitions = evidence?.experiments?.live_definitions;
  const disabled = sending || !!pending || !!connectionError || controlBusy(state) || sceneBusy;
  const review = {pinRead,definitions,disabled,retryEvidence,
    approve:state.role === "administrator" ? (pin:Pin) => {
      if (disabled || !pins?.includes(pin) || !approvalEvidence(pin,definitions)) return;
      void operate("/approve",{tool:pin.tool,digest:pin.pending});
    } : undefined};
  return <>
    <aside className="rail">
      <Landscape night/>
      <Mark/>
      <nav aria-label="页面章节">{[...(state.live_calls ? [["live","实时调用"]] : []),
        ...(course ? [["scene","场景演示"]] : []), ["overview","运行概览"], ["upstreams","上游与工具"],
        ["control","配置控制"],["pins","工具指纹"],["audit","操作审计"],["experiments","运行实验"],["evidence","历史记录"]].map(([id,label]) =>
        <a key={id} aria-current={(showLive ? id === "live" : showScene ? id === "scene" : (route || "#overview") === "#" + id) ? "page" : undefined} href={"#" + id}><Icon name={id}/>{label}</a>)}</nav>
      <div className="rail-foot">MCPGuard 2.4<span>本机控制台</span></div>
    </aside>
    <main className={showLive ? "show-live" : ""}>
      <Landscape/>
      <header id={showLive ? "live" : showScene ? "scene" : "overview"}><div><h1>{showLive ? "实时调用" : showScene ? "场景演示" : "运行概览"}</h1>
        {!showLive && !showScene && <p>当前管理网关 · 指标不含独立实验子网关</p>}</div>
        <div className="session"><span className={connectionError ? "error" : "connected"}>{connectionError ? "连接中断" : "已连接"}</span>
          <span className="role">{state.role === "administrator" ? "管理员" : "只读"}</span>
          <button className="secondary" onClick={() => changeSession("")}>退出</button></div>
      </header>
      {connectionError && <p role="alert" className="error">{connectionError}</p>}
      {showLive && state.control_epoch && <LiveCalls key={state.control_epoch} token={token} get={getData}
        epoch={state.control_epoch} instance={state.instance_id} status={status} {...review}/>}
      {course && <div hidden={!showScene}><Scene key={state.control_epoch} state={state} audit={audit} pins={pins}
        updated={updated} blocked={!!connectionError || sending || !!pending} submit={submitControl} busyChanged={setSceneBusy}
        read={async (path, signal) => (await getData(path, token, "GET", undefined, signal)).json()}/></div>}
      <fieldset className="management" hidden={!!showScene || !!showLive} disabled={sceneBusy || !!connectionError}>
          <div className="cards">
            <div className="card"><span>活动请求</span><strong>{metrics?.mcpguard_proxy_active_requests ?? "—"}</strong></div>
            <div className="card"><span>排队请求</span><strong>{metrics?.mcpguard_proxy_queued_requests ?? "—"}</strong></div>
            <div className="card"><span>上游服务器</span><strong>{state.upstreams.length}</strong></div>
            <div className="card"><span>撤销工具</span><strong>{state.revoked_tools}</strong></div>
          </div>
          <section className="panel"><h2>平均请求耗时</h2>{!showLive && !showScene && (metrics ? <Latency metrics={metrics}/> : <p>网关指标入口未启用。</p>)}</section>
          <section className="panel" id="upstreams"><h2>上游与工具</h2>
            <div className="table-scroll"><table><thead><tr><th>服务器</th><th>回环端口</th><th>最近状态</th><th>熔断</th><th>注册工具</th></tr></thead>
              <tbody>{state.upstreams.map((upstream) => <tr key={upstream.id}>
                <td>{upstream.id}</td><td>{upstream.port}</td><td>{upstream.last_status || "—"}</td><td>{states[upstream.circuit] ?? "—"}</td>
                <td>{upstream.tools.map((tool) => <span className={tool.revoked ? "tool revoked" : "tool"} key={tool.name}>{tool.name}{tool.revoked ? " · 已撤销" : ""}</span>)}</td>
              </tr>)}</tbody></table></div>
          </section>
          <section className="panel" id="control"><h2>配置控制</h2>
            <dl className="versions">{([["配置", state.config_version], ["策略", state.policy_version], ["目录", state.catalog_version], ["故障规则", state.fault_rule_version]]).map(
              ([label, value]) => <div key={label}><dt>{label}</dt><dd>{value || "—"}</dd></div>)}</dl>
            <p>故障注入状态 <strong>{state.faults_stopped ? "已停止" : "允许按规则执行"}</strong></p>
            {state.role === "administrator" && <div className="actions">{actions.map((action) => <button key={action.path}
              className={action.path === "/faults/stop" ? "secondary danger" : "secondary"}
              onClick={() => void operate(action.path)}
              disabled={sending || pending !== null || controlBusy(state) ||
                        (action.path === "/faults/stop" && state.faults_stopped)}>{action.name}</button>)}</div>}
            {status && <p className="notice" aria-live="polite">{status}</p>}
          </section>
          <section className="panel" id="pins"><h2>工具指纹</h2>
            {state.live_calls && !showLive && <>
              {status && <p className="live-confirm" data-testid="live-confirm" role="status">{status}</p>}
              <Pending {...review}/>
            </>}
            {pins && pins.length ? <div className="table-scroll"><table><thead><tr><th>工具</th><th>已批准</th><th>待审</th>{!state.live_calls && <th>操作</th>}</tr></thead>
              <tbody>{pins.map((pin) => <tr key={pin.tool}><td>{pin.tool}</td>
                <td className="digest">{pin.approved || "—"}</td><td className="digest">{pin.pending || "—"}</td>
                {!state.live_calls && <td>{state.role === "administrator" && pin.pending && /^[a-f0-9]{64}$/.test(pin.pending) &&
                  <button className="secondary" disabled={sending || pending !== null || controlBusy(state)}
                          onClick={() => void operate("/approve", { tool: pin.tool, digest: pin.pending })}>批准待审指纹</button>}</td>}</tr>)}</tbody></table></div>
            : !state.live_calls && <p>{pinRead.kind === "loading" ? "正在读取工具指纹…" :
                pinRead.kind === "unavailable" ? "指纹信息暂时不可用" : "当前没有登记的工具指纹"}</p>}
          </section>
          <section className="panel" id="audit"><h2>操作审计</h2>
            {audit.length ? <div className="table-scroll"><table><thead><tr><th>时间 UTC</th><th>操作</th><th>来源</th><th>结果</th></tr></thead>
              <tbody>{audit.map((item) => <tr key={item.seq}><td>{item.recorded_at}</td><td>{names[item.operation] ?? item.operation}</td>
                <td>{item.actor === "administrator" ? "管理接口" : "进程信号"}</td>
                <td>{auditOutcome(item)}</td></tr>)}</tbody></table></div> : <p>暂无已记录的控制操作。</p>}
          </section>
          {state.experiments_available === false ?
            <section className="panel" id="experiments"><h2>运行实验</h2><p>当前网关未开启实验任务。课堂演示请另行启动 make demo-v2。</p></section> :
            <Experiments key={token} token={token} administrator={state.role === "administrator"} request={getData}
                         control={state} submitControl={submitControl} onCourse={setCourse}/>}
          <section className="panel" id="evidence"><h2>历史记录</h2><p>仅显示服务启动时载入的历史归档，与当前运行分开。</p>
            {evidence && !evidence.experiments?.live_definitions ? <div className="evidence">{([["Agent 诊断报告", evidence.workflow], ["Trace 传播图", evidence.trace],
                ["实验对照", evidence.experiments]] as const).map(([title, record]) =>
                <details key={title} onToggle={title === "Trace 传播图" ? (event) => setTraceOpen(event.currentTarget.open) : undefined}>
                  <summary>{title}</summary>
                  {title === "Trace 传播图" && traceOpen && <TraceGraph record={record}/>}
                  {title === "Trace 传播图" ? <details><summary>原始记录</summary><pre>{JSON.stringify(record, null, 2)}</pre></details>
                    : <pre>{JSON.stringify(record, null, 2)}</pre>}
                </details>)}</div>
            : <p>当前管理端口未配置实验记录。</p>}
          </section>
      </fieldset>
    </main>
  </>;
}

createRoot(document.getElementById("root")!).render(<App />);
