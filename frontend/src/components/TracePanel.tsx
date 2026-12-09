import type { PlanStepView, StepRuntimeState, TraceItem } from "../types";
import { formatDuration } from "../utils";
import { ResultTable } from "./ResultTable";

const STATUS_LABELS: Record<string, string> = {
  pending: "待执行",
  running: "执行中",
  succeeded: "成功",
  failed: "失败",
  timeout: "超时",
  skipped: "已跳过",
};

interface TracePanelProps {
  steps: PlanStepView[];
  items: TraceItem[];
  states: Record<string, StepRuntimeState>;
  onClose: () => void;
}

export function TracePanel({ steps, items, states, onClose }: TracePanelProps) {
  const byStep = new Map(items.map((item) => [item.step_id, item]));
  return (
    <aside className="trace-panel" aria-label="推导轨迹">
      <header className="trace-head">
        <div>
          <h3>推导轨迹</h3>
          <p>计划 · SQL · 结果摘要，逐步骤可回看</p>
        </div>
        <button type="button" className="btn-text" onClick={onClose} aria-label="收起轨迹">
          收起
        </button>
      </header>

      {steps.length === 0 ? (
        <p className="trace-empty">执行分析计划后，这里会显示每个步骤的编译 SQL 与结果摘要。</p>
      ) : (
        <ol className="trace-list">
          {steps.map((step, index) => {
            const item = byStep.get(step.id);
            const state = states[step.id];
            const status = item?.status ?? state?.status ?? "pending";
            const rows = item?.output_summary?.rows;
            const columns = item?.output_summary?.columns ?? [];
            return (
              <li className={`trace-item trace-${status}`} key={step.id}>
                <span className="trace-node" aria-hidden="true" />
                <div className="trace-body">
                  <div className="trace-title">
                    <span className="trace-index">步骤 {index + 1}</span>
                    <span className="trace-summary">{item?.summary ?? step.summary}</span>
                    <span className={`trace-status trace-${status}`}>
                      {STATUS_LABELS[status] ?? status}
                    </span>
                  </div>
                  <div className="trace-meta">
                    <span>{item?.step_type ?? step.type}</span>
                    <span>·</span>
                    <span>{item ? formatDuration(item.duration_ms) : "—"}</span>
                    <span>·</span>
                    <span>{item?.row_count ?? state?.rowCount ?? 0} 行</span>
                    {item?.cached ? <span className="trace-cached">缓存命中</span> : null}
                  </div>
                  {item?.error ? <p className="trace-error">{item.error}</p> : null}
                  {item ? (
                    <details className="trace-detail">
                      <summary>计划 JSON 与编译 SQL</summary>
                      <pre>{item.sql}</pre>
                      <pre>{JSON.stringify(item.plan_step, null, 2)}</pre>
                    </details>
                  ) : null}
                  {item && columns.length && rows?.length ? (
                    <details className="trace-detail">
                      <summary>结果摘要（{rows.length} 行）</summary>
                      <ResultTable
                        columns={columns}
                        rows={rows}
                        truncated={item.output_summary.truncated}
                        totalRows={item.row_count}
                      />
                    </details>
                  ) : null}
                </div>
              </li>
            );
          })}
        </ol>
      )}
    </aside>
  );
}
