import { useEffect, useState } from "react";

import { api, errorMessage } from "../api/client";
import { ChartView } from "../components/ChartView";
import { ResultTable } from "../components/ResultTable";
import { Spinner } from "../components/Spinner";
import type { SharePayload } from "../types";
import { formatDateTime, formatDuration } from "../utils";

const STEP_TYPE_LABELS: Record<string, string> = {
  group_agg: "分组汇总",
  compare_period: "周期对比",
  anomaly_detect: "异动检测",
  attribute: "归因拆解",
  drilldown: "下钻",
  export: "取数导出",
};

function shareToken(): string {
  const parts = window.location.pathname.split("/").filter(Boolean);
  return parts[0] === "share" ? (parts[1] ?? "") : "";
}

export function SharePage() {
  const [payload, setPayload] = useState<SharePayload | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    const token = shareToken();
    if (!token) {
      setError("分享链接不完整");
      return;
    }
    api
      .getShare(token)
      .then(setPayload)
      .catch((caught) => setError(errorMessage(caught)));
  }, []);

  if (error) {
    return (
      <div className="share-page">
        <div className="share-error">
          <h1>无法打开分享</h1>
          <p>{error}</p>
        </div>
      </div>
    );
  }

  if (!payload) {
    return (
      <div className="share-page">
        <Spinner label="正在加载只读回放视图…" />
      </div>
    );
  }

  const replayByStep = new Map(payload.replay.results.map((item) => [item.step_id, item]));
  const chartByStep = new Map(
    (payload.replay.charts.length ? payload.replay.charts : payload.charts).map((item) => [
      item.step_id,
      item.chart,
    ]),
  );

  return (
    <div className="share-page">
      <header className="share-topbar">
        <div className="brand">
          <span className="brand-mark" aria-hidden="true">
            <svg viewBox="0 0 32 32" width="22" height="22" fill="none">
              <path
                d="M8 6.5h12.5L25 11v14.5H8z"
                stroke="currentColor"
                strokeWidth="1.8"
                strokeLinejoin="round"
              />
              <path
                d="M13 12v9m0 0 6-2.5M13 21l6 2.5M19 12v9"
                stroke="currentColor"
                strokeWidth="1.6"
                strokeLinecap="round"
              />
            </svg>
          </span>
          <span className="brand-text">
            <span className="brand-name">{payload.dataset.name}</span>
            <span className="brand-tag">
              只读分享 · 数据集版本 v{payload.dataset.version}
            </span>
          </span>
        </div>
        <span className="share-readonly">只读回放视图</span>
      </header>

      <main className="share-main">
        <section className="share-meta-card">
          <h1>{payload.session.title}</h1>
          <p>
            分享于 {formatDateTime(payload.created_at)} · 原始会话创建于{" "}
            {formatDateTime(payload.session.created_at)} ·{" "}
            {payload.dataset.row_count.toLocaleString("zh-CN")} 行数据
          </p>
          <p className={payload.replay.verified ? "replay-ok" : "replay-warn"}>
            {payload.replay.available
              ? payload.replay.verified
                ? "回放校验：已用锁定的 Parquet 快照重执行已存计划，结果可复现。"
                : `回放校验未通过${payload.replay.error ? `：${payload.replay.error}` : "。"}`
              : "该会话暂无可回放的成功计划，以下展示已存轨迹与结果。"}
          </p>
        </section>

        <section className="share-conversation">
          {payload.messages.map((message) => (
            <article className={`chat-message ${message.role}`} key={message.id}>
              <span className="message-avatar" aria-hidden="true">
                {message.role === "user" ? "你" : "AI"}
              </span>
              <div className="message-bubble">{message.content}</div>
            </article>
          ))}
        </section>

        {payload.replay.results
          .filter((item) => item.rows.length)
          .map((item) => (
            <section className="result-card" key={item.step_id}>
              <header className="result-head">
                <h3>{STEP_TYPE_LABELS[item.step_type] ?? item.step_type}</h3>
                <span className="meta-chip">
                  {item.status === "succeeded" ? "回放成功" : item.status} ·{" "}
                  {formatDuration(item.duration_ms)}
                </span>
              </header>
              {chartByStep.get(item.step_id) ? (
                <ChartView chart={chartByStep.get(item.step_id)!} />
              ) : null}
              <ResultTable
                columns={item.columns}
                rows={item.rows}
                truncated={item.truncated}
                totalRows={item.row_count}
              />
            </section>
          ))}

        <section className="share-trace">
          <h2>推导轨迹</h2>
          <p>计划步骤、编译 SQL 与结果摘要，逐步可回看。</p>
          <ol className="trace-list">
            {payload.trace.map((item, index) => (
              <li className={`trace-item trace-${item.status}`} key={`${item.step_id}-${index}`}>
                <span className="trace-node" aria-hidden="true" />
                <div className="trace-body">
                  <div className="trace-title">
                    <span className="trace-index">步骤 {item.sequence + 1}</span>
                    <span className="trace-summary">{item.summary}</span>
                    <span className={`trace-status trace-${item.status}`}>{item.status}</span>
                  </div>
                  <div className="trace-meta">
                    <span>{item.step_type}</span>
                    <span>·</span>
                    <span>{formatDuration(item.duration_ms)}</span>
                    <span>·</span>
                    <span>{item.row_count} 行</span>
                    <span>·</span>
                    <span>数据集 v{item.dataset_version}</span>
                  </div>
                  <details className="trace-detail">
                    <summary>计划与编译 SQL</summary>
                    <pre>{item.sql}</pre>
                    <pre>{JSON.stringify(item.plan_step, null, 2)}</pre>
                  </details>
                  {replayByStep.get(item.step_id)?.rows.length ? (
                    <details className="trace-detail">
                      <summary>回放结果摘要</summary>
                      <ResultTable
                        columns={replayByStep.get(item.step_id)!.columns}
                        rows={replayByStep.get(item.step_id)!.rows}
                        truncated={replayByStep.get(item.step_id)!.truncated}
                        totalRows={replayByStep.get(item.step_id)!.row_count}
                      />
                    </details>
                  ) : null}
                </div>
              </li>
            ))}
          </ol>
        </section>

        <p className="share-footnote">
          只读链接仅展示本次会话的计划与聚合结果；原始数据行不会出现在分享内容中。
        </p>
      </main>
    </div>
  );
}
