import type { PlanView, StepRuntimeState } from "../types";

const STEP_TYPE_LABELS: Record<string, string> = {
  filter: "筛选",
  group_agg: "分组汇总",
  compare_period: "周期对比",
  anomaly_detect: "异动检测",
  attribute: "归因拆解",
  drilldown: "下钻",
  sort: "排序",
  top_n: "Top N",
  limit: "限制行数",
  export: "取数导出",
};

const STATUS_LABELS: Record<string, string> = {
  pending: "待执行",
  running: "执行中",
  succeeded: "完成",
  failed: "失败",
  timeout: "超时",
  skipped: "已跳过",
};

interface PlanPreviewProps {
  plan: PlanView;
  stepStates: Record<string, StepRuntimeState>;
  executing: boolean;
  onConfirm: () => void;
  onCancel: () => void;
}

export function PlanPreview({
  plan,
  stepStates,
  executing,
  onConfirm,
  onCancel,
}: PlanPreviewProps) {
  const pending = plan.status === "pending_confirmation" && !executing;
  return (
    <section className="plan-preview" aria-label="分析计划预览">
      <header className="plan-head">
        <div>
          <h3>{pending ? "分析计划 · 待确认" : "分析计划 · 执行中"}</h3>
          <p className="plan-sub">
            执行前可展开查看每步编译出的 SQL；确认后开始执行，全过程写入推导轨迹。
          </p>
        </div>
        {plan.degraded ? <span className="plan-badge">规则模板降级</span> : null}
      </header>

      <ol className="plan-steps">
        {plan.steps.map((step, index) => {
          const state = stepStates[step.id];
          const status = state?.status ?? "pending";
          return (
            <li className={`plan-step status-${status}`} key={step.id}>
              <span className="plan-step-index">{index + 1}</span>
              <div className="plan-step-body">
                <div className="plan-step-title">
                  <span className="plan-type-chip">{STEP_TYPE_LABELS[step.type] ?? step.type}</span>
                  <span className="plan-step-summary">{step.summary}</span>
                  <span className={`plan-step-status status-${status}`}>
                    {STATUS_LABELS[status] ?? status}
                  </span>
                </div>
                {state?.rowCount !== undefined ? (
                  <span className="plan-step-meta">
                    {state.rowCount} 行 · {state.durationMs ?? 0}ms
                  </span>
                ) : null}
                {step.sql ? (
                  <details className="sql-detail">
                    <summary>查看编译 SQL</summary>
                    <pre>{step.sql}</pre>
                  </details>
                ) : null}
              </div>
            </li>
          );
        })}
      </ol>

      {pending ? (
        <footer className="plan-actions">
          <button type="button" className="btn-primary plan-confirm" onClick={onConfirm}>
            确认并执行
          </button>
          <button type="button" className="btn-text" onClick={onCancel}>
            取消
          </button>
        </footer>
      ) : null}
    </section>
  );
}
