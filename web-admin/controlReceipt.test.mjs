import assert from "node:assert/strict";
import test from "node:test";
import { auditOutcome, controlBusy, receiptMessage, receiptOutcome } from "./src/controlReceipt.ts";

const receipt = { ticket: 5, control_epoch: "old", afterPoll: 4 };
const pending = { submitted: 5, completed: 4, result: "published", control_epoch: "old", control_pending: true, poll: 5 };
const done = { ...pending, completed: 5, control_pending: false };

test("restored durable high-water mark is idle and permits new submissions", () => {
  const restored = { ...pending, control_pending: false, submitted: 5, completed: 0, result: "idle", control_epoch: "new" };
  assert.equal(controlBusy(restored), false);
  assert.equal(controlBusy(pending), true);
  assert.equal(receiptOutcome(receipt, restored), "epoch_changed");
  assert.equal(receiptOutcome({ ...receipt, job_id: 5 }, restored), "epoch_changed");
});

test("ignore all state fetches started before the receipt was read", () => {
  assert.equal(receiptOutcome(receipt, { ...done, poll: 4 }), "waiting");
  assert.equal(receiptOutcome(receipt, { ...done, control_epoch: "earlier", poll: 3 }), "waiting");
  assert.equal(receiptOutcome(receipt, pending), "waiting");
  assert.equal(receiptOutcome(receipt, done), "applied");
});

test("match ticket and epoch before reporting the control result", () => {
  assert.equal(receiptOutcome(receipt, { ...done, control_epoch: "new" }), "epoch_changed");
  assert.equal(receiptOutcome(receipt, { ...done, control_epoch: undefined }), "epoch_changed");
  assert.equal(receiptOutcome(receipt, { ...done, result: "rejected" }), "rejected");
  assert.equal(receiptOutcome(receipt, { ...done, result: "idle" }), "unconfirmed");
  assert.equal(receiptOutcome(receipt, { ...done, submitted: 6, completed: 6 }), "unconfirmed");
  assert.equal(receiptOutcome(receipt, { ...done, submitted: 6, control_pending: true }), "applied");
});

test("legacy gateways fall back to the counter comparison and label missing epoch evidence", () => {
  const previous = { ticket: 5, afterPoll: 4 };
  const old = { submitted: 5, completed: 4, result: "published", poll: 5 };
  assert.equal(controlBusy(old), true);
  assert.equal(receiptOutcome(previous, old), "waiting");
  assert.equal(controlBusy({ ...old, completed: 5 }), false);
  assert.equal(receiptOutcome(previous, { ...old, completed: 5 }), "legacy");
  assert.match(receiptMessage("legacy"), /旧版/);
});

test("a durable publication audit does not claim application by the running gateway", () => {
  assert.equal(auditOutcome({ outcome: "published", outcome_scope: "sqlite_commit" }), "数据库已提交");
  assert.equal(auditOutcome({ outcome: "published" }), "已记录提交");
  assert.equal(auditOutcome({ outcome: "rejected" }), "已拒绝");
  assert.equal(auditOutcome({ outcome: "pending" }), "未知");
});
