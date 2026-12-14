import { useEffect, useMemo, useRef, useState } from "react";
import * as echarts from "echarts/core";
import { GraphChart } from "echarts/charts";
import { TooltipComponent } from "echarts/components";
import { CanvasRenderer } from "echarts/renderers";
import { graphData, key, relationStyles, selectTrace } from "./traceGraphData";

echarts.use([GraphChart, TooltipComponent, CanvasRenderer]);

export function TraceGraph({ record }: { record: Record<string, unknown> }) {
  const graph = useMemo(() => graphData(record), [record]);
  const [selected, setSelected] = useState("");
  const traceId = graph.traceIds.includes(selected) ? selected : graph.traceIds[0];
  const view = useMemo(() => selectTrace(graph, traceId ?? ""), [graph, traceId]);
  const target = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const container = target.current;
    if (!container || !view.nodes.length) return;
    const chart = echarts.init(container, undefined, { renderer: "canvas" });
    chart.setOption({
      animation: false,
      tooltip: { renderMode: "richText" },
      series: [{
        name: "Trace 关系", type: "graph", layout: "circular", roam: true,
        edgeSymbol: ["none", "arrow"], edgeSymbolSize: 7,
        data: view.nodes.map((node) => ({
          id: key(node.id), name: node.event, symbolSize: node.failed ? 18 : 12,
          itemStyle: { color: node.failed ? "#b13838" : "#12766a" },
        })),
        links: view.edges.map((edge) => ({
          source: key(edge.source), target: key(edge.target), value: relationStyles[edge.relation].label,
          lineStyle: { color: relationStyles[edge.relation].color,
                       type: relationStyles[edge.relation].dashed ? "dashed" : "solid" },
        })),
      }],
    });
    const observer = new ResizeObserver(() => chart.resize());
    observer.observe(container);
    return () => { observer.disconnect(); chart.dispose(); };
  }, [view]);

  if (!traceId) return <p>这份记录没有可绘制的 Trace 跨度。</p>;
  const relationships = new Set(view.edges.map((edge) => edge.relation));
  return <>
    <label className="trace-select">Trace
      <select value={traceId} onChange={(event) => setSelected(event.target.value)}>
        {graph.traceIds.map((id) => <option key={id} value={id}>{id.slice(0, 12)}</option>)}
      </select>
    </label>
    <div className="trace-graph" ref={target} role="img"
         aria-label={`Trace 传播图，${view.nodes.length} 个跨度，${view.edges.length} 条关系`}/>
    <ul className="trace-legend">
      <li><span style={{ backgroundColor: "#12766a" }}/>未标记失败</li>
      <li><span style={{ backgroundColor: "#b13838" }}/>失败跨度</li>
      {[...relationships].map((name) => <li key={name}><span style={{ backgroundColor: relationStyles[name].color }}/>
        {relationStyles[name].label}</li>)}
    </ul>
    {(graph.unresolved > 0 || view.omittedNodes > 0 || view.omittedEdges > 0) &&
      <p>缺失端点的关系 {graph.unresolved} 条。当前视图省略 {view.omittedNodes} 个跨度、{view.omittedEdges} 条关系。</p>}
    <details><summary>查看记录中的关系</summary>
      <ul>{view.edges.map((edge, index) => <li key={index}>
        {edge.source[1]} → {edge.target[1]} · {relationStyles[edge.relation].label}
      </li>)}</ul>
    </details>
  </>;
}
