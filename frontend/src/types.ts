export interface User {
  id: string;
  email: string;
  display_name: string;
}

export interface DatasetColumn {
  name: string;
  dtype: string;
  temporal_format?: string | null;
}

export interface DatasetTable {
  id: string;
  name: string;
  position: number;
  row_count: number;
  column_count: number;
  columns: DatasetColumn[];
}

export interface ParseReportTable {
  name: string;
  internal_name?: string;
  row_count: number;
  column_count: number;
  skipped_rows?: number;
  empty_rows?: number;
  hidden?: boolean;
  skipped?: boolean;
  warnings?: string[];
  parser?: string;
}

export interface ParseReport {
  generated_at?: string;
  duration_ms?: number;
  parser?: string;
  file_type?: string;
  total_rows?: number;
  tables?: ParseReportTable[];
  warnings?: string[];
  encoding?: string;
}

export interface Dataset {
  id: string;
  owner_id: string;
  name: string;
  original_filename: string;
  file_type: string;
  size_bytes: number;
  version: number;
  status: string;
  row_count: number;
  table_count: number;
  created_at: string;
  updated_at: string;
  tables: DatasetTable[];
  parse_report: ParseReport;
  warnings: string[];
}

export interface DatasetList {
  items: Dataset[];
  total: number;
}

export type SemanticType = "temporal" | "categorical" | "numeric" | "metric" | "text" | "id";

export interface TemporalProfile {
  format: string;
  granularity: string;
  min: string | null;
  max: string | null;
  period_count: number;
  sampled?: boolean;
  estimated?: boolean;
}

export interface CategoricalProfile {
  values: Array<{ value: string; count: number }>;
  truncated: boolean;
  cardinality: number;
}

export interface NumericProfile {
  min: number | null;
  max: number | null;
  mean: number | null;
  std: number | null;
  p25?: number | null;
  p50: number | null;
  p75?: number | null;
  p95: number | null;
  negative_rate: number;
  zero_count: number;
  outlier_count: number;
}

export interface MetricProfile {
  metric_kind: "summable" | "avg" | "ratio";
  default_agg: "sum" | "avg";
  unit_guess: "amount" | "count" | "percentage" | "unknown";
}

export interface ColumnProfile {
  name: string;
  position: number;
  dtype: string;
  semantic_type: SemanticType;
  null_count: number;
  null_rate: number;
  distinct_count: number;
  cardinality_ratio: number;
  samples: string[];
  business_synonyms: string[];
  sampled: boolean;
  confidence: number;
  temporal?: TemporalProfile;
  categorical?: CategoricalProfile;
  numeric?: NumericProfile;
  metric?: MetricProfile;
}

export interface TableSample {
  strategy?: string;
  total_rows?: number;
  sampled_rows?: number;
  confidence?: number;
}

export interface TableProfile {
  name: string;
  row_count: number;
  sample: TableSample;
  columns: ColumnProfile[];
}

export interface Profile {
  dataset_id: string;
  version: number;
  generated_at: string;
  tables: TableProfile[];
}

export interface UploadResult {
  dataset: Dataset;
  profile: Profile;
}

// ---------------------------------------------------------------------------
// 会话 / 问数（P1）
// ---------------------------------------------------------------------------

export interface Session {
  id: string;
  dataset_id: string;
  dataset_version: number;
  title: string;
  preview_enabled: boolean;
  created_at: string;
  updated_at: string;
}

export interface ChatMessage {
  id: string;
  role: "user" | "assistant" | "system";
  content: string;
  plan_id: string | null;
  created_at: string;
}

export interface SessionDetail extends Session {
  messages: ChatMessage[];
}

export interface PlanStepView {
  id: string;
  type: string;
  summary: string;
  sql?: string | null;
}

export interface PlanView {
  id: string;
  status: string;
  table?: string | null;
  intent?: string;
  rationale?: string | null;
  degraded?: boolean;
  notes?: string[];
  steps: PlanStepView[];
}

export interface MessageCreated {
  message_id: string;
  plan: PlanView | null;
  job_id: string | null;
  degraded: boolean;
  notes: string[];
  stream_from?: number | null;
}

export interface TraceItem {
  step_id: string;
  sequence: number;
  step_type: string;
  summary: string;
  plan_step: Record<string, unknown>;
  sql: string;
  dataset_version: number;
  output_summary: {
    columns?: string[];
    rows?: Array<Record<string, unknown>>;
    truncated?: boolean;
  };
  row_count: number;
  duration_ms: number;
  status: string;
  error: string | null;
  cached: boolean;
  created_at: string;
}

export interface ChartSpec {
  type: "bar" | "line" | "table";
  option: Record<string, unknown>;
}

export interface StepRuntimeState {
  status: "pending" | "running" | "succeeded" | "failed" | "timeout" | "skipped";
  durationMs?: number;
  rowCount?: number;
  error?: string | null;
}
