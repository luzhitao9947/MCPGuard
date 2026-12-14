import assert from "node:assert/strict";
import test from "node:test";
import { experimentChartData } from "./src/experimentChartData.ts";

test("chart uses recorded denominators and preserves zero outcomes", () => {
  const chart = experimentChartData("diagnosis", {O1: {top1_location_accuracy: 0},
    O2: {top1_location_accuracy: 0.75}, fabricated: {top1_location_accuracy: 2}});
  assert.deepEqual(chart.rows.map(({label, display}) => [label, display]), [["O1", "0.0%"], ["O2", "75.0%"]]);
  const invalid = experimentChartData("stream", {pass: {normal_attempted: 3, normal_completed: 4}});
  assert.deepEqual(invalid.rows, []);
});

test("performance keeps the measured values on a common axis", () => {
  const chart = experimentChartData("performance", {v1: {short: {goodput_repeat_mean: 42}},
    v2: {short: {goodput_repeat_mean: 47}}});
  assert.deepEqual(chart.rows.map(({label, value, maximum}) => [label, value, maximum]),
    [["v1 short", 42, 47], ["v2 short", 47, 47]]);
});
