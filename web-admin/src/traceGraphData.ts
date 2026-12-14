export const relationStyles = {
  parent: { label: "父子跨度", color: "#59768e", dashed: false },
  data_dependency: { label: "数据依赖", color: "#147c70", dashed: false },
  retry: { label: "重试", color: "#ab6814", dashed: true },
  fallback: { label: "降级", color: "#90519d", dashed: true },
  span_link: { label: "跨度关联", color: "#687192", dashed: true },
  observed_fault_association: { label: "故障观测关联", color: "#a63434", dashed: true },
};

type Relation = keyof typeof relationStyles;
type SpanId = [string, string];
export type TraceNode = { id: SpanId; event: string; failed: boolean };
export type TraceEdge = { source: SpanId; target: SpanId; relation: Relation };

function object(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function spanId(id: unknown): id is SpanId {
  return Array.isArray(id) && id.length === 2 &&
    typeof id[0] === "string" && /^[a-f0-9]{32}$/.test(id[0]) &&
    typeof id[1] === "string" && /^[a-f0-9]{16}$/.test(id[1]);
}

export function key(id: SpanId) {
  return id.join("/");
}

export function graphData(record: Record<string, unknown> | null) {
  const nodes = new Map<string, TraceNode>();
  for (const row of Array.isArray(record?.nodes) ? record.nodes : []) {
    if (object(row) && spanId(row.id) && typeof row.event === "string" && typeof row.failed === "boolean") {
      nodes.set(key(row.id), { id: row.id, event: row.event.slice(0, 96), failed: row.failed });
    }
  }
  const edges: TraceEdge[] = [];
  let unresolved = Array.isArray(record?.unresolved) ? record.unresolved.length : 0;
  for (const row of Array.isArray(record?.edges) ? record.edges : []) {
    if (!object(row) || !spanId(row.source) || !spanId(row.target) || typeof row.relation !== "string" ||
        !Object.hasOwn(relationStyles, row.relation)) continue;
    if (!nodes.has(key(row.source)) || !nodes.has(key(row.target))) {
      unresolved++;
      continue;
    }
    edges.push({ source: row.source, target: row.target, relation: row.relation as Relation });
  }
  return { nodes: [...nodes.values()], edges, unresolved, traceIds: [...new Set([...nodes.values()].map(({id}) => id[0]))] };
}

export function selectTrace(graph: ReturnType<typeof graphData>, traceId: string) {
  const all = graph.nodes.filter(({id}) => id[0] === traceId);
  const nodes = all.slice(0, 80);
  const shown = new Set(nodes.map(({id}) => key(id)));
  const edges = graph.edges.filter((edge) => shown.has(key(edge.source)) && shown.has(key(edge.target))).slice(0, 240);
  const totalEdges = graph.edges.filter(({source, target}) => source[0] === traceId || target[0] === traceId).length;
  return { nodes, edges, omittedNodes: all.length - nodes.length, omittedEdges: totalEdges - edges.length };
}
