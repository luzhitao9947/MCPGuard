import assert from "node:assert/strict";
import test from "node:test";
import { graphData, selectTrace } from "./src/traceGraphData.ts";

const trace = "a".repeat(32);
const other = "b".repeat(32);
const id = (i, name = trace) => [name, i.toString(16).padStart(16, "0")];
const node = (i, name = trace) => ({id: id(i, name), event: "mcp.tool.execute", failed: i === 2});

test("keeps recorded relation types and leaves unresolved edges out of the graph", () => {
  const record = {
    nodes: [node(1), node(2), node(1, other), {id: "invalid"}],
    edges: [
      {source: id(1), target: id(2), relation: "parent"},
      {source: id(1), target: id(2), relation: "retry"},
      {source: id(1, other), target: id(2), relation: "span_link"},
      {source: id(3), target: id(2), relation: "fallback"},
      {source: id(1), target: id(2), relation: "unrecognized"},
    ],
    unresolved: [{}],
  };
  const data = graphData(record);
  assert.equal(data.unresolved, 2);
  assert.deepEqual(data.traceIds, [trace, other]);
  const selected = selectTrace(data, trace);
  assert.deepEqual(selected.edges.map((entry) => entry.relation), ["parent", "retry"]);
  assert.equal(selected.omittedEdges, 1);
  assert.equal(selected.nodes[1].failed, true);
});

test("bounds the rendered graph without silently dropping the omission counts", () => {
  const data = graphData({
    nodes: Array.from({length: 81}, (_, i) => node(i + 1)),
    edges: Array.from({length: 241}, () => ({source: id(1), target: id(2), relation: "data_dependency"})),
  });
  const selected = selectTrace(data, trace);
  assert.equal(selected.nodes.length, 80);
  assert.equal(selected.edges.length, 240);
  assert.equal(selected.omittedNodes, 1);
  assert.equal(selected.omittedEdges, 1);
});
