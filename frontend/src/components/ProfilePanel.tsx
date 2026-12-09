import { useEffect, useState } from "react";

import type { ColumnProfile, Dataset, Profile, TableProfile } from "../types";
import {
  dtypeLabel,
  formatDuration,
  formatNumber,
  formatPercent,
  granularityLabel,
  metricKindLabel,
  semanticLabel,
  semanticTone,
  unitLabel,
} from "../utils";

interface ProfilePanelProps {
  dataset: Dataset;
  profile: Profile;
}

function formatLabel(format: string | undefined): string {
  if (!format) {
    return "日期";
  }
  const map: Record<string, string> = {
    datetime: "日期时间",
    ISO_DATETIME: "日期时间",
    excel_serial: "Excel 序列号",
    "YYYY-MM": "YYYY-MM",
    "YYYY-MM-DD": "YYYY-MM-DD",
    "YYYY/M/D": "YYYY/M/D",
    "YYYY/M": "YYYY/M",
    "YYYYMMDD": "YYYYMMDD",
    "YYYYMM": "YYYYMM",
    "YYYY": "年份",
    "YYYY年": "YYYY年",
    "中文年月日": "中文年月日",
    "中文年月": "中文年月",
    "YYYY-Www": "ISO 周",
    "M/D/YYYY": "M/D/YYYY",
  };
  return map[format] ?? format;
}

function ColumnFacts({ column }: { column: ColumnProfile }) {
  if (column.semantic_type === "temporal" && column.temporal) {
    const temporal = column.temporal;
    return (
      <>
        <span className="fact-line">
          <strong>{formatLabel(temporal.format)}</strong>
          <span className="fact-sep">·</span>
          {granularityLabel(temporal.granularity)}粒度
          <span className="fact-sep">·</span>
          {temporal.period_count} 个周期
        </span>
        <span className="fact-sub">
          {temporal.min ?? "—"} ~ {temporal.max ?? "—"}
          {temporal.estimated ? " · 抽样估计" : ""}
        </span>
      </>
    );
  }

  if (column.semantic_type === "metric" && column.metric) {
    const numeric = column.numeric;
    return (
      <>
        <span className="fact-line">
          <strong>{metricKindLabel(column.metric.metric_kind)}</strong>
          <span className="fact-sep">·</span>
          默认{column.metric.default_agg === "sum" ? "求和" : "均值"}
          <span className="fact-sep">·</span>
          {unitLabel(column.metric.unit_guess)}
        </span>
        {numeric ? (
          <span className="fact-sub">
            范围 {formatNumber(numeric.min)} ~ {formatNumber(numeric.max)} · 均值{" "}
            {formatNumber(numeric.mean)}
          </span>
        ) : null}
      </>
    );
  }

  if (column.semantic_type === "categorical" && column.categorical) {
    const categorical = column.categorical;
    return (
      <>
        <span className="value-chips">
          {categorical.values.slice(0, 6).map((item) => (
            <span className="value-chip" key={item.value} title={`${item.count} 行`}>
              {item.value}
            </span>
          ))}
          {categorical.truncated || categorical.values.length > 6 ? (
            <span className="value-chip value-chip-more">…</span>
          ) : null}
        </span>
        <span className="fact-sub">共 {categorical.cardinality} 个取值</span>
      </>
    );
  }

  if (column.semantic_type === "id") {
    return (
      <>
        <span className="fact-line">唯一标识列</span>
        <span className="fact-sub">{column.distinct_count.toLocaleString("zh-CN")} 个不重复值</span>
      </>
    );
  }

  const sample = column.samples.filter(Boolean).slice(0, 2).join("；");
  return (
    <>
      <span className="fact-line">{column.semantic_type === "text" ? "自由文本" : "数值"}</span>
      <span className="fact-sub" title={sample}>
        {sample || "—"}
      </span>
    </>
  );
}

function TableProfileView({ table }: { table: TableProfile }) {
  const sample = table.sample ?? {};
  return (
    <div className="table-profile">
      <div className="table-profile-head">
        <span className="table-name">{table.name}</span>
        <span className="table-meta">
          {table.row_count.toLocaleString("zh-CN")} 行 · {table.columns.length} 列
        </span>
        <span className={`sample-chip${sample.strategy === "hybrid" ? " is-sampled" : ""}`}>
          {sample.strategy === "hybrid"
            ? `抽样 ${formatPercent(sample.confidence, 0)}`
            : "全量画像"}
        </span>
      </div>
      <div className="table-scroll">
        <table className="profile-table">
          <thead>
            <tr>
              <th>列名</th>
              <th>语义</th>
              <th>类型</th>
              <th>画像信息</th>
              <th>空值率</th>
              <th>同义词</th>
            </tr>
          </thead>
          <tbody>
            {table.columns.map((column) => (
              <tr key={column.name}>
                <td className="cell-name" title={column.name}>
                  {column.name}
                </td>
                <td>
                  <span className={`semantic-chip tone-${semanticTone(column.semantic_type)}`}>
                    {semanticLabel(column.semantic_type)}
                  </span>
                </td>
                <td className="cell-dtype">{dtypeLabel(column.dtype)}</td>
                <td className="cell-facts">
                  <ColumnFacts column={column} />
                </td>
                <td className="cell-null">{formatPercent(column.null_rate, 1)}</td>
                <td className="cell-synonyms">
                  {column.business_synonyms.length
                    ? column.business_synonyms.slice(0, 3).map((synonym) => (
                        <span className="synonym-chip" key={synonym}>
                          {synonym}
                        </span>
                      ))
                    : "—"}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}

export function ProfilePanel({ dataset, profile }: ProfilePanelProps) {
  const [activeIndex, setActiveIndex] = useState(0);

  useEffect(() => {
    setActiveIndex(0);
  }, [dataset.id]);

  const tables = profile.tables ?? [];
  const activeTable = tables[Math.min(activeIndex, Math.max(tables.length - 1, 0))];
  const report = dataset.parse_report ?? {};

  return (
    <section className="profile-card">
      <header className="profile-ready">
        <span className="ready-mark" aria-hidden="true">
          <svg viewBox="0 0 24 24" width="18" height="18" fill="none">
            <path
              d="m5 12.5 4.2 4.2L19 7"
              stroke="currentColor"
              strokeWidth="2.2"
              strokeLinecap="round"
              strokeLinejoin="round"
            />
          </svg>
        </span>
        <div className="ready-copy">
          <h3>画像已就绪</h3>
          <p>列级语义识别完成，可以基于这份数据开始提问</p>
        </div>
        <div className="ready-meta">
          <span className="meta-chip">{dataset.row_count.toLocaleString("zh-CN")} 行</span>
          <span className="meta-chip">{dataset.table_count} 张表</span>
          <span className="meta-chip">解析 {formatDuration(report.duration_ms)}</span>
          <span className="meta-chip">{report.parser ?? "—"}</span>
        </div>
      </header>

      {dataset.warnings.length > 0 ? (
        <div className="warning-box">
          <span className="warning-title">解析提示</span>
          <ul>
            {dataset.warnings.map((warning) => (
              <li key={warning}>{warning}</li>
            ))}
          </ul>
        </div>
      ) : null}

      {tables.length > 1 ? (
        <div className="table-tabs" role="tablist">
          {tables.map((table, index) => (
            <button
              key={table.name}
              type="button"
              role="tab"
              aria-selected={index === activeIndex}
              className={`table-tab${index === activeIndex ? " is-active" : ""}`}
              onClick={() => setActiveIndex(index)}
            >
              {table.name}
            </button>
          ))}
        </div>
      ) : null}

      {activeTable ? <TableProfileView table={activeTable} /> : <p className="muted">暂无画像数据</p>}
    </section>
  );
}
