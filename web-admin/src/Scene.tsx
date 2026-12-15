import { useEffect, useRef, useState } from "react";
import type { Journal, Pin, State } from "./main";
import { controlBusy, receiptMessage, receiptOutcome, type Receipt, type SubmitControl } from "./controlReceipt";
import { jobMatches, labelLimit, observation, recover, tool, type Job, type Observation, type Result } from "./courseData";
import { TraceGraph } from "./TraceGraph";
import "./style.css";
import "./scene.css";

const drawings: Record<string,string> = {
  live: "M2 12h5l3-9 4 18 3-9h5",
  scene: "M4 4h16v16H4z M10 8l6 4-6 4z",
  overview: "M3 3h7v7H3z M14 3h7v7h-7z M3 14h7v7H3z M14 14h7v7h-7z",
  upstreams: "M9 3h6v6H9z M3 16h6v5H3z M15 16h6v5h-6z M12 9v4M6 16v-3h12v3",
  control: "M4 7h5m4 0h7M4 17h9m4 0h3M9 4h4v6H9zM13 14h4v6h-4z",
  pins: "M12 2l8 3v6q0 6-8 11-8-5-8-11V5z M8 11l3 3 5-6",
  audit: "M5 3h14v18H5z M9 8h6M9 12h6M9 16h3",
  experiments: "M8 3h8M10 3v7L4 20h16L14 10V3M8 14h8",
  evidence: "M3 12a9 9 0 1 0 3-7L3 8m0-5v5h5M12 7v5l3 2",
  arrow: "M4 12h16m-6-6 6 6-6 6", check: "M4 12l5 5L20 6",
  agent: "M4 6h16v13H4zM12 3v3M9 11v2m6-2v2M9 16h6M1 10v4m22-4v4",
  server: "M3 4h18v6H3zM3 14h18v6H3zM7 7h1m-1 10h1",
  stop: "M4 4h16v16H4z M9 9h6v6H9z",
};
export function Icon({name}: {name: string}) {
  return <svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8"
    strokeLinecap="round" strokeLinejoin="round"><path d={drawings[name]}/></svg>;
}
export function Mark() {
  return <div className="brand"><span className="brand-icon" aria-hidden="true">
    <svg viewBox="0 0 48 48" focusable="false" fill="currentColor">
      <path d="M8 1h32l7 7v32l-7 7H8l-7-7V8Z" fill="#a53426" stroke="#e6c782" strokeWidth="1.6"/>
      <path d="M10 4h28l6 6v28l-6 6H10l-6-6V10Z" fill="none" stroke="#f3d89d" opacity=".7"/>
      <path d="M9 14q6 2 13-5l2-3 2 3q7 7 13 5l-4 4H13Z"/>
      <path d="M16 19h16v3H16Z" fill="#efc476"/>
      <path d="M19 19v3m5-3v3m5-3v3" stroke="#a53426" strokeWidth="2"/>
      <path d="M6 22q6 3 12-1h12q6 4 12 1l-5 5H11Z"/>
      <path d="M12 28h24l2 11h-9v-4a5 5 0 0 0-10 0v4h-9Z"/>
      <path d="M8 39h11m10 0h11" stroke="#efc476" strokeWidth="2" strokeLinecap="round"/>
    </svg></span>
    <div><strong>MCPGuard</strong><small>智能体网关</small></div></div>;
}

const phases = [
  ["正常诊断", "运行诊断", "先查日志和指标，再探测 TCP", "启动独立实验网关，并发读取夹具日志和实时指标。两项结束后，连接本机 TCP 监听端口。", "三个工具都返回 200，TCP 已连接。"],
  ["正常调用", "探测稳定版本", "工具能否正常响应？", "通过主网关向 catalog__inspect 发送固定参数 demo。网关先检查批准的工具指纹。", "HTTP 200，工具返回 stable。"],
  ["定义变化", "切换定义并探测", "工具悄悄改了输入规则", "把目录夹具切换到新版定义，再发送同一请求。网关会先核对实际定义。", "HTTP 403，网关隔离定义并保留待审指纹。"],
  ["人工审批", "批准待审指纹并复测", "核对差异，再决定是否放行", "仅批准下方待审摘要。收到网关已应用的回执后，再次调用同一工具。", "HTTP 200，工具返回 schema，待审指纹清空。"],
  ["故障注入", "发布故障并探测", "让指定请求遇到一次受控故障", "发布预置配置，确认已应用后发送 course-fault。规则在转发前返回错误。", "HTTP 503，记录命中的故障规则。"],
  ["停止与恢复", "停止故障注入", "停止注入后，工具能否恢复？", "持久化停止故障注入，确认已应用后重发相同请求。原审批记录继续有效。", "HTTP 200，工具返回 schema。"],
];
const verdicts = ["诊断完成", "稳定版本可用", "定义变化已隔离", "新定义已放行", "命中预置故障", "工具调用已恢复"];
const paths = ["", "", "", "/approve", "/reload", "/faults/stop"];
const operation = ["", "", "", "approve", "reload", "stop_faults"];
const taskStates: Record<string,string> = {FAILED:"执行失败", CANCELLED:"已取消", TIMED_OUT:"已超时", INTERRUPTED:"已中断"};
type Entry = Observation & {receipts:Receipt[]};
type View = {state:State; audit:Journal[]; pins:Pin[]|null; updated:string; blocked:boolean;
  submit:SubmitControl; busyChanged:(busy:boolean)=>void; read:(path:string,signal:AbortSignal)=>Promise<unknown>};

function limitText(p?: Entry) {
  const limit = labelLimit(p?.probe);
  return limit === undefined ? "未采集" : limit + " 个字符";
}
function Difference({base, change}: {base?:Entry;change:Entry}) {
  const p = change.probe!;
  return <div className="diff">
    <div><b>label.maxLength</b><span>原上限 {limitText(base)}</span><Icon name="arrow"/><strong>新上限 {limitText(change)}</strong></div>
    <div><span>原批准指纹</span><code>{p.approved}</code></div>
    <div><span>待审指纹</span><code>{p.pending}</code></div>
    <details><summary>对照本轮两份工具定义</summary>
      <pre>{JSON.stringify({原定义:base?.probe?.definition,变更定义:p.definition},null,2)}</pre></details>
  </div>;
}

function Evidence({entry, audit, phase}: {entry:Entry; audit:Journal[]; phase:number}) {
  const [graphOpen, setGraphOpen] = useState(false);
  const p = entry.probe;
  const rows = audit.filter(row => row.ticket === entry.id && row.operation === "experiment_run" ||
    row.operation === operation[phase] && entry.receipts.some(r => r.ticket === row.ticket));
  return <div className="proof">
    <div className="proof-title"><b>调用证据</b><span>任务 #{entry.id} · {p ? "主网关" : "实验子网关"}</span></div>
    {entry.workflow && <div className="diagnostic">{["logs","metrics","active"].map((k,i)=>{
      const item = entry.workflow!.steps[k], a = item.attempts.at(-1)!;
      return <div key={k}><strong>{["日志读取","指标采样","TCP 探测"][i]} · {a.status}</strong>
        <span>{[item.data.entries?.length + " 条夹具日志", Object.keys(item.data.metrics ?? {}).length + " 项实时指标",
          "已连接 · " + item.data.elapsed_us + " μs"][i]}</span><code>{a.id}</code></div>;
    })}</div>}
    {p && <p>请求 <code>{p.request_id}</code> · {tool} · 往返 {(p.duration_us/1000).toFixed(2)} ms</p>}
    <p>Trace ID <code>{entry.traceId}</code></p>
    <details onToggle={e => setGraphOpen(e.currentTarget.open)}><summary>查看调用链与跨度</summary>
      {graphOpen && <TraceGraph record={entry.trace}/>}
      {p && <ol>{p.spans.map(s => <li key={s.id}><code>{s.event}</code> · {s.duration_us} μs · {s.failed ? "标记失败" : "未标记失败"}</li>)}</ol>}
    </details>
    <details><summary>控制回执与审计</summary>
      {entry.receipts.length ? entry.receipts.map(r => <p key={r.ticket}>票号 #{r.ticket} · 已由本页确认应用 · 会话 {r.control_epoch?.slice(0,8)}</p>) :
        <p>来自当前会话的任务记录，本页没有提交时的控制回执。</p>}
      {rows.length ? rows.map(r => <p key={r.seq}>#{r.ticket} · {r.operation} · {r.outcome_scope === "sqlite_commit" ? "数据库提交" : "控制记录"} · {r.outcome} · {r.recorded_at} UTC</p>) :
        <p>当前审计窗口尚未采集到对应项。</p>}
    </details>
    <details><summary>查看原始任务结果</summary><pre>{JSON.stringify(p ?? entry.workflow,null,2)}</pre></details>
  </div>;
}

export function Scene(props:View) {
  const {state, updated, pins, audit, blocked, busyChanged} = props;
  const latest = useRef(props);
  latest.current = props;
  const [entries, setEntries] = useState<Entry[]>([]);
  const [selected, select] = useState(0);
  const [progress, setProgress] = useState("正在读取会话任务");
  const [failure, fail] = useState("");
  const [issues, setIssues] = useState<string[]>([]);
  const [failedJob, setFailedJob] = useState<number>();
  const [confirmed, setConfirmed] = useState<Receipt>();
  const session = useRef<AbortController>();
  const active = useRef(false);
  const epoch = state.control_epoch!;
  const reader = state.role !== "administrator";
  const current = entries.length;
  const complete = current === phases.length;
  const index = Math.min(selected, current);
  const entry = entries[index], phase = phases[index];
  const changed = entries[2];
  const pin = pins?.find(item => item.tool === tool);
  const matches = pin?.pending && pin.pending === changed?.probe?.pending && pin.approved === changed?.probe?.approved;
  const disabled = reader ? "只读角色可查看证据，操作须使用管理员令牌。" :
    blocked || controlBusy(state) ? "等待管理网关恢复连接或处理上一项操作。" :
    !epoch ? "缺少当前控制会话标识。" : current === 3 && !confirmed && !matches ? "等待当前待审摘要与本轮记录匹配。" :
    current === 4 && state.faults_stopped ? "本会话已停止故障注入，请重启演示。" : "";

  useEffect(() => {
    const controller = new AbortController();
    session.current = controller;
    const {signal} = controller;
    let timer:ReturnType<typeof setTimeout>;
    let signature = "";
    async function restore() {
      try {
        const read = latest.current.read;
        const jobs = await read("/experiments/jobs",signal) as Job[];
        const relevant = jobs.filter(j => j.experiment_id === "course" || j.experiment_id === "workflow").sort((a,b)=>a.job_id-b.job_id);
        const key = JSON.stringify(relevant.map(j=>[j.job_id,j.state]));
        if (key === signature) return;
        const loaded = await recover(relevant,epoch,async id =>
          await read("/experiments/jobs/" + id + "/results",signal) as Result);
        if (!signal.aborted) {
          signature = key;
          setEntries(loaded.entries.map(row=>({...row,receipts:[]})));
          setIssues(loaded.issues); select(Math.min(loaded.entries.length,5)); fail("");
        }
      } catch {
        signature = "";
        if (!signal.aborted) fail("无法读取本会话的完整记录，请检查实验与记录。");
      } finally {
        if (!signal.aborted) {
          setProgress("");
          if (reader) timer = setTimeout(restore,2200);
        }
      }
    }
    void restore();
    return () => { controller.abort(); clearTimeout(timer); busyChanged(false); };
  }, [epoch,reader,busyChanged]);

  async function execute() {
    if (active.current || progress || complete || disabled || !session.current) return;
    const {signal} = session.current;
    const step = current;
    const propsNow = latest.current;
    active.current = true; busyChanged(true); fail(""); setFailedJob(undefined); select(step);
    const receipts:Receipt[] = confirmed ? [confirmed] : [];
    function ensureCurrent() {
      signal.throwIfAborted();
      if (latest.current.state.control_epoch !== epoch) throw new Error("网关控制会话已更换");
    }
    async function waitFor<T>(read:()=>Promise<T|undefined>, ms:number) {
      const deadline = performance.now()+ms;
      while (performance.now()<deadline) {
        ensureCurrent();
        const value = await read();
        ensureCurrent();
        if (value !== undefined) return value;
        await new Promise(resolve => setTimeout(resolve,220));
      }
      throw new Error("在限定时间内无法确认，请查看运行实验和审计记录。");
    }
    async function apply(path:string, payload?:object) {
      ensureCurrent();
      setProgress("正在提交操作");
      const receipt = await propsNow.submit(path,payload);
      ensureCurrent();
      if (receipt.control_epoch !== epoch) throw new Error("网关控制会话已更换");
      setProgress("已受理 #" + receipt.ticket + " · 等待应用");
      await waitFor(async () => {
        const outcome = receiptOutcome(receipt,latest.current.state);
        if (outcome === "waiting") return;
        if (outcome !== "applied") throw new Error(receiptMessage(outcome));
        return true;
      },12000);
      receipts.push(receipt);
      return receipt;
    }
    try {
      if (paths[step] && !confirmed) {
        const receipt = await apply(paths[step],step === 3 ? {tool,digest:changed.probe!.pending} : undefined);
        const live = latest.current.state;
        if (step === 4 && (live.config_version !== "fault" || live.fault_rule_version !== "pre-request" || live.faults_stopped) ||
            step === 5 && !live.faults_stopped) throw new Error("控制回执与当前运行状态不符");
        setConfirmed(receipt);
      }
      const receipt = await apply("/experiments/run",step ? {experiment_id:"course",step} : {experiment_id:"workflow"});
      const id = receipt.job_id;
      if (!id || id !== receipt.ticket) throw new Error("缺少对应的任务编号");
      setFailedJob(id);
      const path = "/experiments/jobs/" + id;
      const job = await waitFor(async () => {
        const row = await propsNow.read(path,signal) as Job;
        if (!jobMatches(row,id,step)) throw new Error("任务标识或阶段不符");
        if (row.state === "RUNNING" || row.state === "QUEUED") {
          setProgress("任务 #" + id + (row.state === "QUEUED" ? " 排队中" : " 执行中"));
          return;
        }
        if (row.state !== "SUCCEEDED") throw new Error("任务 #" + id + " " + (taskStates[row.state] ?? "状态未知"));
        return row;
      },step ? 35000 : 80000);
      const payload = await propsNow.read(path + "/results",signal) as Result;
      ensureCurrent();
      const observed = observation(job,payload,id,step,epoch,entries);
      setEntries([...entries,{...observed,receipts}]); setConfirmed(undefined); setFailedJob(undefined);
    } catch (err) {
      if (!signal.aborted) fail(err instanceof SyntaxError ? "任务结果解析失败" :
        err instanceof Error ? err.message : "请求失败，请检查连接。");
    } finally {
      if (!signal.aborted) { active.current = false; setProgress(""); busyChanged(false); }
    }
  }

  const inspecting = index < current;
  const status = entry?.probe?.status;
  const route = index === 0 ? ["诊断客户端","实验子网关","诊断工具"] : ["固定探测","主网关",
    status === 403 ? "仅预检定义" : status === 503 ? "未转发调用" : "目录工具"];
  const tone = status === 403 ? "warn" : status === 503 ? "fault" : "ok";
  const stageStatus = (i:number) => entries[i] ? (entries[i].receipts.length ? "已验证" : "已观测") :
    i !== current ? "未开始" : progress ? "执行中" : failure ? "失败" : i === 3 && !confirmed ? "等待人工审批" : "待执行";
  return <section className="scene" aria-label="场景演示">
    <div className="source"><b>当前运行</b><span>确定性流程 · 无模型推理</span>
      <span>会话 <code>{epoch?.slice(0,10)}</code></span><span>最近更新 {updated}</span></div>
    {issues.length > 0 && <p className="notice">当前会话另有任务 {issues.join("，")}。<a href="#experiments">查看任务详情</a></p>}
    <div className="workspace">
      <div className="steps panel">
        <div className="steps-title"><b>演示流程</b><span>{current} / 6</span></div>
        <ol>{phases.map(([name],i)=><li key={name}><button className={entries[i] ? "done" : ""} aria-current={i===index?"step":undefined}
          disabled={i>current || !!progress} onClick={()=>select(i)}>
          <span>{entries[i] ? <Icon name="check"/> : String(i+1).padStart(2,"0")}</span>
          <div><strong>{name}</strong><small>{stageStatus(i)}{entries[i]?.probe && " · HTTP " + entries[i].probe!.status}</small></div>
        </button></li>)}</ol>
        <small>按顺序操作，点击已完成阶段可回看证据。</small>
      </div>
      <div className={"stage panel " + tone}>
        <div className="path">
          <div className="path-label"><span>步骤 0{index+1}　/　{phase[0]}</span><span>{index ? tool : "独立实验任务"}</span></div>
          <div className="route">{route.map((name,i)=><div key={name}><span><Icon name={["agent","pins","server"][i]}/></span>{name}</div>)}</div>
        </div>
        <div className="stage-body">
          <h2>{phase[2]}</h2><p>{phase[3]}</p>
          <p className="expected"><b>预期</b>　{phase[4]}</p>
          {(index === 3 || index === 2) && changed && <Difference base={entries[1]} change={changed}/>}
          <div aria-live="polite" className="actual">
            {entry ? <><b>{status ? "HTTP " + status : "TCP 已连接"}</b><strong>{verdicts[index]}</strong>
              {status === 403 && <code>definition_quarantined</code>}{status === 503 && <code>course-fault</code>}</> :
              <span>{progress || (failure ? "验证失败" : "实际结果 · 尚未执行")}</span>}
          </div>
          {failure && !inspecting && <p role="alert" className="error">{failure} {failedJob && <a href="#experiments">查看任务 #{failedJob}</a>}</p>}
          <div className="step-actions">
            {inspecting ? complete && index===5 ? <strong>六个阶段已完成</strong> :
              <button disabled={!!progress} onClick={()=>select(Math.min(current,5))}>
              {complete ? "回到最后阶段" : "下一步 · "+phases[current][0]} <Icon name="arrow"/></button> :
              <button className={index===5 ? "stop" : ""} disabled={!!progress || !!disabled} onClick={()=>void execute()}>
                <Icon name={index===5?"stop":index===3?"pins":"scene"}/>{confirmed ? "已应用 · 重新探测" : phase[1]}</button>}
            {entry && <button className="jump" onClick={()=>document.getElementById("proof")?.scrollIntoView()}>查看调用证据 ↓</button>}
          </div>
          {(reader || (!inspecting && disabled)) && <p className="reason">{disabled}</p>}
          {entry && <div id="proof"><Evidence key={entry.id} entry={entry} audit={audit} phase={index}/></div>}
        </div>
      </div>
    </div>
    <details className="repeat" open={complete}><summary>如何开始新一轮演示？</summary>
      <p>在启动终端按 Ctrl+C，等进程退出后再次运行 <code>make demo-v2</code>。用新地址和新令牌连接。刷新网页不会重置审批或持久化急停。</p></details>
  </section>;
}
