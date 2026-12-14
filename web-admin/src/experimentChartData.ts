const ratios: Record<string, [string, string, string]> = {
  stream: ["normal_completed", "normal_attempted", "正常请求完成"],
  security: ["violation_applied", "violation_attempted", "夹具中违规操作生效"],
  resilience: ["complete", "tasks", "完整完成"],
};

function record(value: unknown): Record<string, unknown> | null {
  return value && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : null;
}

function metric(value: unknown) {
  return typeof value === "number" && Number.isFinite(value) && value >= 0 ? value : null;
}

export function experimentChartData(kind: string, data: Record<string, unknown> | null) {
  if (!data) return null;
  const ratio = ratios[kind];
  if (ratio) {
    const [count, total, title] = ratio;
    return {title, rows: Object.entries(data).flatMap(([label, entry]) => {
      const group = record(entry);
      const value = metric(group?.[count]), maximum = metric(group?.[total]);
      return value !== null && maximum !== null && maximum > 0 && value <= maximum
        ? [{label, value, maximum, display: `${value} / ${maximum}`}] : [];
    })};
  }
  if (kind === "diagnosis") {
    return {title: "已标记故障中的定位准确率", rows: Object.entries(data).flatMap(([label, entry]) => {
      const value = metric(record(entry)?.top1_location_accuracy);
      return value !== null && value <= 1 ? [{label, value, maximum: 1, display: `${(value * 100).toFixed(1)}%`}] : [];
    })};
  }
  if (kind === "performance") {
    const measurements = Object.entries(data).flatMap(([version, group]) =>
      Object.entries(record(group) ?? {}).flatMap(([load, entry]) => {
        const value = metric(record(entry)?.goodput_repeat_mean);
        return value !== null ? [{label: `${version} ${load}`, value}] : [];
      }));
    const maximum = Math.max(1, ...measurements.map(({value}) => value));
    return {title: "每秒成功完成请求数", rows: measurements.map((entry) =>
      ({...entry, maximum, display: entry.value.toFixed(1)}))};
  }
  return null;
}
