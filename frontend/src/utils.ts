import type { MetricProfile, SemanticType } from "./types";

export const MAX_UPLOAD_BYTES = 50 * 1024 * 1024;

export function formatBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) {
    return "0 B";
  }
  const units = ["B", "KB", "MB", "GB"];
  const exponent = Math.min(Math.floor(Math.log(bytes) / Math.log(1024)), units.length - 1);
  const value = bytes / Math.pow(1024, exponent);
  return `${value >= 10 || exponent === 0 ? value.toFixed(0) : value.toFixed(1)} ${units[exponent]}`;
}

export function formatDateTime(iso: string | undefined | null): string {
  if (!iso) {
    return "—";
  }
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) {
    return iso;
  }
  return new Intl.DateTimeFormat("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  }).format(date);
}

export function formatNumber(value: number | null | undefined, digits = 2): string {
  if (value === null || value === undefined || Number.isNaN(value)) {
    return "—";
  }
  const abs = Math.abs(value);
  if (abs >= 100_000_000) {
    return `${(value / 100_000_000).toFixed(2)} 亿`;
  }
  if (abs >= 10_000) {
    return `${(value / 10_000).toFixed(2)} 万`;
  }
  if (Number.isInteger(value)) {
    return value.toLocaleString("zh-CN");
  }
  return value.toLocaleString("zh-CN", {
    maximumFractionDigits: digits,
    minimumFractionDigits: 0,
  });
}

export function formatPercent(rate: number | null | undefined, digits = 0): string {
  if (rate === null || rate === undefined || Number.isNaN(rate)) {
    return "—";
  }
  return `${(rate * 100).toFixed(digits)}%`;
}

export function formatDuration(ms: number | undefined): string {
  if (ms === undefined) {
    return "—";
  }
  if (ms < 1000) {
    return `${ms}ms`;
  }
  return `${(ms / 1000).toFixed(1)}s`;
}

export const SEMANTIC_META: Record<SemanticType, { label: string; tone: string }> = {
  temporal: { label: "时间", tone: "temporal" },
  categorical: { label: "类别", tone: "categorical" },
  metric: { label: "指标", tone: "metric" },
  numeric: { label: "数值", tone: "numeric" },
  id: { label: "标识", tone: "id" },
  text: { label: "文本", tone: "text" },
};

export function semanticLabel(value: string): string {
  return SEMANTIC_META[value as SemanticType]?.label ?? value;
}

export function semanticTone(value: string): string {
  return SEMANTIC_META[value as SemanticType]?.tone ?? "text";
}

export function granularityLabel(value: string | undefined): string {
  const map: Record<string, string> = {
    day: "日",
    week: "周",
    month: "月",
    year: "年",
  };
  return value ? (map[value] ?? value) : "—";
}

export function metricKindLabel(kind: MetricProfile["metric_kind"] | undefined): string {
  const map: Record<string, string> = {
    summable: "可加（求和）",
    avg: "均值",
    ratio: "比率",
  };
  return kind ? (map[kind] ?? kind) : "—";
}

export function unitLabel(unit: MetricProfile["unit_guess"] | undefined): string {
  const map: Record<string, string> = {
    amount: "金额",
    count: "计数",
    percentage: "百分比",
    unknown: "未知",
  };
  return unit ? (map[unit] ?? unit) : "—";
}

export function dtypeLabel(dtype: string): string {
  const map: Record<string, string> = {
    int: "整数",
    float: "小数",
    string: "文本",
    datetime: "日期时间",
    bool: "布尔",
  };
  return map[dtype] ?? dtype;
}
