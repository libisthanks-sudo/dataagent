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
  type: "bar" | "line" | "table" | "waterfall";
  option: Record<string, unknown>;
}

// ---------------------------------------------------------------------------
// 洞察 / 引导式降级 / 导出分享（P2）
// ---------------------------------------------------------------------------

export interface AttributionContributor {
  dimension: string;
  member: string;
  current_value: number | null;
  previous_value: number | null;
  delta: number;
  contribution: number;
}

export interface DimensionRanking {
  dimension: string;
  importance: number;
  dimension_delta: number;
  gross_delta: number;
  top_member: string | null;
  top_delta: number | null;
  member_count: number;
}

export interface AttributionInsight {
  metric: string;
  period: string;
  total_delta: number;
  contributors: AttributionContributor[];
  dimension_ranking: DimensionRanking[];
  notes: string[];
  recommended_dimension: string | null;
  period_count: number;
  metric_kind: string;
}

export interface AnomalyInsight {
  degraded: boolean;
  method: string;
  threshold: number;
  period_count: number;
  latest: Record<string, unknown> | null;
  anomaly_periods: string[];
  notes: string[];
  conclusion: string;
}

export interface Insights {
  anomaly?: AnomalyInsight;
  attribution?: AttributionInsight;
  suggestions?: string[];
}

export interface GuidedTemplate {
  id: string;
  kind: "query" | "compare" | "attribution" | string;
  title: string;
  question: string;
  description: string;
}

export interface Capabilities {
  llm_configured: boolean;
  llm_available: boolean;
  mode: "assistant" | "guided" | string;
  retry_after_seconds: number;
  last_error?: string | null;
}

export interface TemplatesPayload extends Capabilities {
  templates: GuidedTemplate[];
}

export interface TemplateRun {
  message_id: string;
  plan: PlanView | null;
  job_id: string | null;
  degraded: boolean;
  notes: string[];
  template_id: string;
}

export interface ShareCreate {
  token: string;
  url: string;
  created_at: string;
  dataset_version: number;
}

export interface ShareTraceItem extends TraceItem {
  input_summary?: Record<string, unknown>;
}

export interface ShareReplayResult {
  step_id: string;
  step_type: string;
  columns: string[];
  rows: Array<Record<string, unknown>>;
  row_count: number;
  truncated: boolean;
  status: string;
  duration_ms: number;
}

export interface SharePayload {
  token: string;
  created_at: string;
  dataset: {
    id: string;
    name: string;
    version: number;
    row_count: number;
    table_count: number;
  };
  session: {
    id: string;
    title: string;
    created_at: string;
    dataset_version: number;
  };
  messages: Array<{ id: string; role: string; content: string; created_at: string }>;
  plans: Array<{
    id: string;
    intent: string;
    status: string;
    created_at: string;
    table?: string | null;
    rationale?: string | null;
    steps: PlanStepView[];
  }>;
  trace: ShareTraceItem[];
  charts: Array<{ step_id: string; chart: ChartSpec }>;
  replay: {
    available: boolean;
    verified: boolean;
    plan_id?: string;
    error?: string;
    results: ShareReplayResult[];
    charts: Array<{ step_id: string; chart: ChartSpec }>;
  };
}

export interface StepRuntimeState {
  status: "pending" | "running" | "succeeded" | "failed" | "timeout" | "skipped";
  durationMs?: number;
  rowCount?: number;
  error?: string | null;
}
