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
