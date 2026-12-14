export type ControlView = {
  submitted: number;
  completed: number;
  result: string;
  control_epoch?: string;
  control_pending?: boolean;
  poll: number;
};

export type Receipt = { ticket: number; control_epoch?: string; job_id?: number; afterPoll: number };
export type SubmitControl = (path: string, payload?: object) => Promise<Receipt>;

export function controlBusy(view: ControlView) {
  return view.control_pending ?? (view.submitted !== view.completed);
}

export function receiptOutcome(receipt: Receipt, view: ControlView) {
  // A request already in flight when the POST returned may describe the prior process.
  if (view.poll <= receipt.afterPoll) return "waiting";
  if (receipt.control_epoch !== view.control_epoch) return "epoch_changed";
  if (view.completed === receipt.ticket) {
    if (view.result === "rejected") return "rejected";
    if (view.result === "published") return view.control_epoch ? "applied" : "legacy";
  }
  if (controlBusy(view) && view.submitted === receipt.ticket && view.completed < receipt.ticket) return "waiting";
  return "unconfirmed";
}

export function receiptMessage(outcome: ReturnType<typeof receiptOutcome>) {
  switch (outcome) {
    case "waiting": return "操作正在处理";
    case "applied": return "网关已应用操作";
    case "rejected": return "操作被拒绝";
    case "legacy": return "旧版网关报告同号操作已完成，请核对当前状态";
    case "epoch_changed": return "网关控制会话已更换，请核对当前状态";
    case "unconfirmed": return "未能确认本次操作结果，请核对当前状态";
  }
}

export function auditOutcome(record: { outcome: string; outcome_scope?: string }) {
  if (record.outcome === "rejected") return "已拒绝";
  if (record.outcome !== "published") return "未知";
  return record.outcome_scope === "sqlite_commit" ? "数据库已提交" : "已记录提交";
}
