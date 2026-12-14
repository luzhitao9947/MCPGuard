import { useEffect, useState, type FormEvent } from "react";
import { TraceGraph } from "./TraceGraph";
import { experimentChartData } from "./experimentChartData";
import { controlBusy, receiptMessage, receiptOutcome, type ControlView, type Receipt, type SubmitControl } from "./controlReceipt";

type Spec = { experiment_id: string; available: boolean; timeout_seconds: number; parameter?: string; minimum?: number; maximum?: number };
type Job = { job_id: number; experiment_id: string; state: string; stopping: boolean; created_at: number;
  started_at: number | null; finished_at: number | null; exit_code: number | null; result_directory: string | null;
  stdout: string | null; stderr: string | null; result_integrity?: "verified" | "mismatch" | "interrupted" };
type History = { jobs: Job[]; next_before: number | null };
type Request = (path: string, token: string, method?: string, payload?: object) => Promise<Response>;
const labels: Record<string, string> = { stream: "流式安全", security: "安全策略对照", resilience: "容错对照", workflow: "确定性 Agent 诊断",
  performance: "回环性能配对", diagnosis: "故障定位", operations: "运行条件", course: "演示 · 固定探测" };
const states: Record<string, string> = { QUEUED: "排队", RUNNING: "运行中", SUCCEEDED: "完成", FAILED: "失败", CANCELLED: "已取消",
  TIMED_OUT: "超时", INTERRUPTED: "重启中断" };

function record(text?: string): Record<string, unknown> | null {
  try {
    const parsed: unknown = text ? JSON.parse(text) : null;
    return parsed && typeof parsed === "object" && !Array.isArray(parsed) ? parsed as Record<string, unknown> : null;
  } catch { return null; }
}

function ResultChart({ experiment, summary }: { experiment: string; summary: Record<string, unknown> | null }) {
  const chart = experimentChartData(experiment, summary);
  return chart?.rows.length ? <figure className="experiment-chart"><figcaption>{chart.title}</figcaption>
    {chart.rows.map(({label, value, maximum, display}) =>
      <label key={label}><span>{label}</span><meter min="0" max={maximum} value={value}/><span>{display}</span></label>)}
  </figure> : null;
}

export function Experiments({ token, administrator, request, control, submitControl, onCourse }: {
  token: string; administrator: boolean; request: Request; control: ControlView; submitControl: SubmitControl;
  onCourse: (enabled: boolean) => void;
}) {
  const [catalog, setCatalog] = useState<Spec[] | null>(null);
  const [jobs, setJobs] = useState<Job[]>([]);
  const [history, setHistory] = useState<History | null>(null);
  const [loadingHistory, setLoadingHistory] = useState(false);
  const [experiment, selectExperiment] = useState("");
  const [parameter, setParameter] = useState("");
  const [selected, selectJob] = useState<number | null>(null);
  const [files, setFiles] = useState<Record<string, string> | null>(null);
  const [message, setMessage] = useState("");
  const [pending, setPending] = useState(false);
  const [receipt, setReceipt] = useState<Receipt | null>(null);
  const spec = catalog?.find((item) => item.experiment_id === experiment);
  const job = jobs.find((item) => item.job_id === selected) ?? history?.jobs.find((item) => item.job_id === selected);

  useEffect(() => {
    let closed = false;
    let timer: ReturnType<typeof setTimeout>;
    let enabled = false;
    async function refresh() {
      try {
        if (!enabled) {
          const choices = await request("/experiments", token).then((reply) => reply.json() as Promise<Spec[]>);
          if (closed) return;
          enabled = true;
          onCourse(choices.some(item => item.experiment_id === "course" && item.available));
          const regular = choices.filter(item => item.experiment_id !== "course");
          setCatalog(regular);
          const first = regular.find((item) => item.available);
          if (first) { selectExperiment(first.experiment_id); setParameter(String(first.minimum ?? "")); }
        }
        const list = await request("/experiments/jobs", token).then((reply) => reply.json() as Promise<Job[]>);
        if (!closed) setJobs(list);
      } catch { if (!enabled) { if (!closed) onCourse(false); return; } }
      if (!closed) timer = setTimeout(refresh, 900);
    }
    void refresh();
    return () => { closed = true; clearTimeout(timer); };
  }, [request, token, onCourse]);

  useEffect(() => {
    setFiles(null);
    if (!job?.finished_at) return;
    let closed = false;
    void request(`/experiments/jobs/${job.job_id}/results`, token).then((reply) => reply.json() as Promise<{files: Record<string, string>}>).then(
      (result) => { if (!closed) setFiles(result.files); },
      () => { if (!closed) setMessage("无法读取实验结果"); },
    );
    return () => { closed = true; };
  }, [request, token, job?.job_id, job?.finished_at]);

  useEffect(() => {
    if (!receipt) return;
    const outcome = receiptOutcome(receipt, control);
    if (outcome === "waiting") return;
    if (outcome === "applied" && receipt.job_id !== undefined) selectJob(receipt.job_id);
    setMessage(outcome === "applied" ? "网关已受理实验操作，请查看任务状态" : receiptMessage(outcome));
    setReceipt(null);
  }, [control, receipt]);

  async function submit(path: string, payload?: object) {
    setPending(true); setMessage("");
    try {
      setReceipt(await submitControl(path, payload));
      setMessage(payload ? "已提交启动请求" : "已提交取消请求");
    } catch (error) { setMessage(error instanceof Error ? error.message : "请求失败"); }
    finally { setPending(false); }
  }

  async function loadHistory(before?: number) {
    setLoadingHistory(true);
    try {
      const result = await request(`/experiments/history${before ? `?before=${before}` : ""}`, token);
      setHistory(await result.json() as History);
    } catch (error) { setMessage(error instanceof Error ? error.message : "历史记录读取失败"); }
    finally { setLoadingHistory(false); }
  }

  function run(event: FormEvent) {
    event.preventDefault();
    if (!spec?.available) return;
    const payload: Record<string, number | string> = { experiment_id: spec.experiment_id };
    if (spec.parameter) payload[spec.parameter] = Number(parameter);
    void submit("/experiments/run", payload);
  }

  const trace = record(files?.["trace.json"]);
  const capacity = jobs.filter((item) => !item.finished_at).length >= 2;
  return <section className="panel" id="experiments"><h2>运行实验</h2>
    <p>诊断工作流使用隔离子网关。演示固定探测使用本次主网关。历史任务仅供回看。</p>
    {!catalog ? <p>当前管理端口未启用实验任务。</p> : <>
      {administrator && <form className="experiment-form" onSubmit={run}>
        <label>实验类型<select value={experiment} onChange={(event) => {
          selectExperiment(event.target.value);
          setParameter(String(catalog.find((item) => item.experiment_id === event.target.value)?.minimum ?? ""));
        }}>{catalog.map((item) => <option key={item.experiment_id} value={item.experiment_id} disabled={!item.available}>
          {labels[item.experiment_id] ?? item.experiment_id}{item.available ? "" : "（缺少对照构建）"}</option>)}</select></label>
        {spec?.parameter && <label>{spec.parameter === "per_case" ? "每类请求数" : "每轮请求数"}
          <input type="number" min={spec.minimum} max={spec.maximum} step="1" value={parameter} required onChange={(event) => setParameter(event.target.value)}/></label>}
        <button disabled={pending || receipt !== null || controlBusy(control) || capacity || !spec?.available}>启动实验</button>
      </form>}
      {capacity && <p>运行和排队名额已满。</p>}
      {message && <p className="notice" aria-live="polite">{message}</p>}
      {jobs.length ? <div className="table-scroll"><table><thead><tr><th>任务</th><th>实验</th><th>状态</th><th>提交时间</th><th>操作</th></tr></thead>
        <tbody>{[...jobs].sort((left, right) => right.job_id - left.job_id).map((entry) => <tr key={entry.job_id}><td>{entry.job_id}</td>
          <td>{labels[entry.experiment_id] ?? entry.experiment_id}</td><td>{entry.stopping ? "正在取消或终止" : states[entry.state]}</td>
          <td>{new Date(entry.created_at * 1000).toLocaleTimeString()}</td><td className="actions">
            <button className="secondary" onClick={() => selectJob(entry.job_id)}>查看任务 {entry.job_id}</button>
            {administrator && !entry.finished_at && !entry.stopping && <button className="secondary danger" disabled={pending || receipt !== null || controlBusy(control)}
              onClick={() => void submit(`/experiments/jobs/${entry.job_id}/cancel`)}>取消任务 {entry.job_id}</button>}</td></tr>)}</tbody>
      </table></div> : <p>暂无实验任务。</p>}
      <div className="actions"><button className="secondary" disabled={loadingHistory} onClick={() => void loadHistory()}>查看最近历史</button>
        {history?.next_before && <button className="secondary" disabled={loadingHistory}
          onClick={() => void loadHistory(history.next_before ?? undefined)}>较早任务</button>}</div>
      {history && (history.jobs.length ? <div className="table-scroll"><table aria-label="归档实验历史">
        <thead><tr><th>任务</th><th>实验</th><th>状态</th><th>结果完整性</th><th>操作</th></tr></thead>
        <tbody>{history.jobs.map((record) => <tr key={record.job_id}><td>{record.job_id}</td>
          <td>{labels[record.experiment_id] ?? record.experiment_id}</td><td>{states[record.state]}</td>
          <td>{record.result_integrity === "verified" ? "已核对" : record.result_integrity === "mismatch" ? "文件缺失或已变更" : "无可确认结果"}</td>
          <td><button className="secondary" onClick={() => selectJob(record.job_id)}>查看历史任务 {record.job_id}</button></td></tr>)}</tbody>
      </table></div> : <p>暂无更早的任务记录。</p>)}
      {job && <div className="experiment-result"><h3>任务 {job.job_id} · {states[job.state]}</h3>
        {job.started_at && <p>开始 {new Date(job.started_at * 1000).toLocaleTimeString()}</p>}
        {job.finished_at && <p>结束 {new Date(job.finished_at * 1000).toLocaleTimeString()}</p>}
        {job.result_directory && <p>结果目录 {job.result_directory}</p>}{job.exit_code !== null && <p>退出码 {job.exit_code}</p>}
        {job.stdout && <details><summary>标准输出摘要</summary><pre>{job.stdout}</pre></details>}
        {job.stderr && <details><summary>错误输出摘要</summary><pre>{job.stderr}</pre></details>}
        {files && <><ResultChart experiment={job.experiment_id} summary={record(files["summary.json"] ?? files["report.json"])}/>
          {trace && <TraceGraph record={trace}/>}
          {Object.entries(files).map(([name, content]) => <details key={name}><summary>{name}</summary><pre>{content}</pre></details>)}
          {!Object.keys(files).length && <p>没有可读取的实验结果。</p>}</>}
      </div>}
    </>}
  </section>;
}
