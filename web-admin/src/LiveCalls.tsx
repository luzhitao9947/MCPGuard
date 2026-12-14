import { useEffect, useRef, useState } from "react";
import { cursor, decision, definitionPair, emptyFeed, tone, updateFeed, verdict, type Call,
  type LivePage, type Pin } from "./liveData";
import { Icon } from "./Scene";
import "./live.css";

type Props = {
  token:string; epoch:string; instance?:string; status:string; definitions:unknown;
  pins:Pin[] | null; approve?:(pin:Pin)=>void; disabled:boolean;
  get:(path:string,token:string,method:string,payload?:object,signal?:AbortSignal)=>Promise<Response>;
};
const metrics = [
  ["mcpguard_proxy_active_requests","活动请求"],["mcpguard_proxy_queued_requests","排队请求"],
  ["mcpguard_upstream_requests","上游请求"],["mcpguard_reactor_timer_lag_peak_us","事件循环峰值延迟 · μs"]
];
const clock = (ms:number) => new Date(ms).toLocaleTimeString("zh-CN",{hour12:false}) +
  "." + String(ms % 1000).padStart(3,"0");
const duration = (us:number) => us < 1000 ? us + " μs" : (us/1000).toFixed(2) + " ms";
const title = (item:Call) => item.tool || item.method || "未识别的方法";

function Pending({pins,definitions,approve,disabled}:Pick<Props,"pins"|"definitions"|"approve"|"disabled">) {
  const pending = pins?.filter(pin=>pin.pending);
  return <section className="live-pins" aria-label="工具审批">
    {!pending?.length && <small>{pins ? "当前无待审指纹" : "暂未读取到工具指纹"}</small>}
    {pending?.map(pin=>{
      const pair = definitionPair(pin,definitions);
      return <article key={pin.tool} data-testid="live-pending">
        <h2>工具定义待审 · {pin.tool}</h2>
        <p>{pin.approved ? "变化字段 · " + (pin.changed_sections?.join("、") || "缺少分段对照") : "首次登记，尚无已批准版本"}</p>
        {pair?.limits && <p className="live-change">node.maxLength　{pair.limits[0]} → {pair.limits[1]}</p>}
        <div>原批准指纹 <code>{pin.approved || "无"}</code></div>
        <div>待审指纹　 <code>{pin.pending}</code></div>
        {pair ? <details><summary>查看两份已核对摘要的工具定义</summary>
          <pre>{JSON.stringify({已批准:pair.before,当前:pair.after},null,2)}</pre></details> :
          <p>没有与这两项摘要匹配的启动快照，请先核对上游定义。</p>}
        {approve ? <button data-testid="live-approve" disabled={disabled || !/^[a-f0-9]{64}$/.test(pin.pending!)}
          onClick={()=>approve(pin)}>批准待审指纹</button> : <p>只读角色，请联系管理员核对并审批。</p>}
      </article>;
    })}
  </section>;
}

function Summary({row}:{row:Call}) {
  const result = row.summary;
  const sample = result?.metrics;
  if (row.method === "tools/list" && result?.names) {
    return <div><strong>可见工具 {result.tool_count} 项</strong>
      {result.names.map(name=><code className="live-tool" key={name}>{name}</code>)}
      {result.names.length < (result.tool_count ?? 0) && <p>仅列出部分名称</p>}
      {row.decision === "DENY" && <p>目录查询已返回，部分工具未获准展示。</p>}</div>;
  }
  if (sample) return <dl className="live-metrics">{metrics.map(([key,name])=>
    <div key={key}><dt>{name}</dt><dd>{sample[key] ?? "—"}</dd></div>)}</dl>;
  if (result?.tcp_status) return <div><strong>TCP · {result.tcp_status}</strong>
    {result.elapsed_us != null && <span>　探测耗时 {duration(result.elapsed_us)}</span>}
    <p>端口连通性仅反映本次 TCP 连接结果。</p></div>;
  return <p>{row.outcome === "auth_error" ? "请求未通过网关身份验证。" : row.outcome === "denied" ?
    "本次调用已结束。批准后需由客户端发起新请求。" : "没有可展示的工具结果摘要。"}</p>;
}

function CallDetail({row}:{row:Call}) {
  return <section className="live-detail panel" data-testid="live-detail" data-seq={row.seq}>
    <div className="live-head"><h2>调用详情</h2><span>#{row.seq}</span></div>
    <h3>{title(row)}</h3>
    <p className={"live-verdict is-"+tone(row)}>{verdict(row)}　{row.http_status ? "HTTP "+row.http_status : "无 HTTP 状态"}
      {row.rpc_code != null && " · RPC "+row.rpc_code}</p>
    <div className="live-summary"><Summary row={row}/></div>
    <dl className="live-facts">
      <dt>完成时间</dt><dd>{new Date(row.at_ms).toLocaleDateString()} {clock(row.at_ms)} · {duration(row.duration_us)}</dd>
      <dt>MCP 方法</dt><dd>{row.method || "未识别"} · {row.protocol}</dd>
      <dt>安全决定</dt><dd>{decision(row)}{row.decision_tool && " · "+row.decision_tool}</dd>
      {row.reason && <><dt>原因</dt><dd>{row.reason}</dd></>}
      <dt>请求 ID</dt><dd>{row.request_id ?? "未记录"}</dd>
      <dt>Trace ID</dt><dd>{row.trace_id}</dd>
      <dt>跨度 ID</dt><dd>{row.span_id}</dd>
      {row.parent_span_id && <><dt>父跨度</dt><dd>{row.parent_span_id}</dd></>}
    </dl>
    <div className="live-spans"><b>上游跨度</b>
      {!row.upstreams.length && <p>未记录到上游跨度</p>}
      {row.upstreams.map(item=><div key={item.span_id}>
        <b>{item.name} · {item.method || "未知方法"}</b><span>{duration(item.duration_us)}</span>
        <small>{item.submitted ? "已提交" : "未提交"} · {item.http_status ?? "无状态"} · {item.result ?? "未知"} · {item.span_id}</small>
      </div>)}
      {row.upstreams_omitted > 0 && <p>另有 {row.upstreams_omitted} 个跨度未展示</p>}
    </div>
    <details><summary>查看原始观测 JSON</summary><pre>{JSON.stringify(row,null,2)}</pre></details>
  </section>;
}

export function LiveCalls(props:Props) {
  const {get, token, epoch, instance, status} = props;
  const [feed,setFeed] = useState(()=>emptyFeed(epoch));
  const [updated,setUpdated] = useState("");
  const [issue,setIssue] = useState("");
  const [paused,setPaused] = useState<{rows:Call[];selected:number;after:number}>();
  const list = useRef<HTMLDivElement>(null);
  useEffect(()=>{
    const controller = new AbortController();
    let timer:ReturnType<typeof setTimeout>;
    let current = emptyFeed(epoch);
    async function poll() {
      let delay = 450;
      const url = cursor(current);
      try {
        const response = await get(url,token,"GET",undefined,controller.signal);
        const page:LivePage = await response.json();
        if (controller.signal.aborted) return;
        if (page.reset || page.epoch !== epoch) {
          setPaused(undefined); setFeed(emptyFeed(epoch)); setUpdated("");
          setIssue("网关代际已变化，旧记录已清空，请重新连接。");
          return;
        }
        current = updateFeed(current,page,url);
        setFeed(current);
        setUpdated(clock(Date.now()));
        setIssue("");
        if (page.more) delay = 60;
      } catch {
        if (controller.signal.aborted) return;
        setIssue("调用记录暂时不可用，保留上次读数并自动重试。");
        delay = 1500;
      }
      timer=setTimeout(poll,delay);
    }
    void poll();
    return ()=>{controller.abort();clearTimeout(timer);};
  },[epoch,get,token]);

  useEffect(()=>{
    if (!paused && list.current) list.current.scrollTop=0;
  },[feed.next,paused]);
  const rows = paused?.rows ?? feed.calls;
  const selected = paused ? rows.find(c=>c.seq===paused.selected) : rows.at(-1);
  const business = rows.filter(c=>c.method === "tools/call");
  const pause = (seq:number)=>setPaused({rows,selected:seq,after:paused?.after ?? feed.next});
  return <section className="live" data-testid="live">
    <div className="source"><b>当前网关</b><span>实例 <code>{instance || "未命名"}</code></span>
      <span data-testid="live-epoch" data-epoch={epoch}>代际 <code>{epoch.slice(0,10)}</code></span>
      <span>观测更新 {updated || "正在连接"}</span></div>
    {issue && <p role="alert" className="error">{issue}</p>}
    {status && <p className="live-confirm" data-testid="live-confirm" role="status">{status}</p>}
    <Pending {...props} disabled={props.disabled || !!issue}/>
    <div className="live-grid">
      <section className="live-feed panel">
        <div className="live-head"><h2>请求记录</h2>
          <button className="secondary" data-testid="live-follow" disabled={!rows.length}
            onClick={()=>paused ? setPaused(undefined) : pause(feed.next)}>{paused ? "恢复跟随" : "暂停跟随"}</button>
        </div>
        <div className="live-meta"><span>本页工具调用 <b>{business.length}</b> · 全部记录 <b>{rows.length}</b></span>
          {feed.capacity > 0 && <span>网关保留最近 {feed.capacity} 条</span>}</div>
        {paused && <p className="live-note">已暂停跟随 · 暂停期间新增 {feed.next-paused.after} 条</p>}
        {(feed.oldest>1 || feed.dropped>0) && <p className="live-note">
          当前代际已覆盖 {Math.max(feed.oldest-1,0)} 条 · 本页跳过 {feed.lost} 条 · 采集丢弃 {feed.dropped} 条</p>}
        {!updated && !issue && <p className="live-meta">正在读取网关记录…</p>}
        {updated && !issue && !business.length && <div className="live-empty" data-testid="live-empty">
          <Icon name="live"/><strong>等待 ZCode 调用 MCP 工具</strong>
          <p>在客户端发起任务后，这里自动显示调用结果。</p>
        </div>}
        <div className="live-list" ref={list} data-testid="live-list">
          {[...rows].reverse().map(row=><button key={row.seq} data-testid="live-row"
            data-method={row.method || ""} data-seq={row.seq} data-trace={row.trace_id} data-tool={row.tool || ""}
            data-outcome={row.outcome} data-status={row.http_status ?? ""} data-ended-ms={row.at_ms}
            aria-pressed={selected?.seq===row.seq} onClick={()=>pause(row.seq)}>
            <span className="live-stamp">{clock(row.at_ms)}<small>#{row.seq}</small></span>
            <span className="live-name"><b>{title(row)}</b><small>{row.request_id==="live-initial-enrollment" ?
              "启动登记标识" : row.method==="tools/call" ? "工具调用" : row.method==="tools/list" ? "工具目录" : "协议请求"}</small></span>
            <span className={"live-outcome is-"+tone(row)}>{verdict(row)}<small>{row.http_status ? "HTTP "+row.http_status : "无状态"}</small></span>
            <span className="live-time">{duration(row.duration_us)}</span>
          </button>)}
        </div>
        <p className="live-foot">仅展示数据面已结束的请求。ZCode 为预期客户端，未验证请求方身份。</p>
      </section>
      {selected ? <CallDetail key={selected.seq} row={selected}/> :
        <section className="panel live-detail"><h2>调用详情</h2><p>选择记录查看工具结果、安全决定及关联跨度。</p></section>}
    </div>
  </section>;
}
