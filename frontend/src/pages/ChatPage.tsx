import { useCallback, useEffect, useRef, useState } from "react";
import type { FormEvent } from "react";

import { ApiError, api, errorMessage, saveBlob, sessionStreamUrl } from "../api/client";
import { ChartView } from "../components/ChartView";
import { PlanPreview } from "../components/PlanPreview";
import { ResultTable } from "../components/ResultTable";
import { Spinner } from "../components/Spinner";
import { TracePanel } from "../components/TracePanel";
import type {
  ChartSpec,
  Dataset,
  GuidedTemplate,
  Insights,
  PlanStepView,
  PlanView,
  Session,
  ShareCreate,
  StepRuntimeState,
  TraceItem,
  User,
} from "../types";
import { formatDateTime, formatNumber, formatPercent } from "../utils";

interface ChatPageProps {
  user: User;
  dataset: Dataset;
  onBack: () => void;
  onLogout: () => void;
  onSessionExpired: () => void;
}

interface ChatMessageView {
  id: string;
  role: "user" | "assistant";
  content: string;
}

interface StepStartedData {
  step_id: string;
  step_type?: string;
  summary?: string;
}

interface StepDoneData {
  step_id: string;
  status: StepRuntimeState["status"];
  duration_ms: number;
  row_count: number;
  truncated?: boolean;
  error?: string | null;
}

interface ResultData {
  step_id: string;
  step_type?: string;
  columns: string[];
  rows: unknown[][];
  total_rows: number;
  truncated: boolean;
}

interface ChartsData {
  step_id: string;
  chart: ChartSpec;
}

interface MessageDeltaData {
  delta: string;
  done?: boolean;
  content?: string;
}

interface DoneData {
  status: string;
  notes?: string[];
  insights?: Insights;
  suggestions?: string[];
}

interface ErrorData {
  message: string;
}

const SUGGESTIONS = [
  "上月各渠道收入占比",
  "各区域收入",
  "为什么收入下降了",
  "总收入是多少",
];
const GUIDED_KIND_LABELS: Record<string, string> = {
  query: "问数",
  compare: "对比",
  attribution: "异动归因",
};

function localId(prefix: string): string {
  return `${prefix}-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
}

export function ChatPage({ user, dataset, onBack, onLogout, onSessionExpired }: ChatPageProps) {
  const [session, setSession] = useState<Session | null>(null);
  const [messages, setMessages] = useState<ChatMessageView[]>([]);
  const [draft, setDraft] = useState("");
  const [plan, setPlan] = useState<PlanView | null>(null);
  const [stepStates, setStepStates] = useState<Record<string, StepRuntimeState>>({});
  const [chart, setChart] = useState<ChartSpec | null>(null);
  const [result, setResult] = useState<{
    columns: string[];
    rows: unknown[][];
    truncated: boolean;
    totalRows: number;
  } | null>(null);
  const [traceItems, setTraceItems] = useState<TraceItem[]>([]);
  const [traceOpen, setTraceOpen] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [executing, setExecuting] = useState(false);
  const [input, setInput] = useState("");
  const [insights, setInsights] = useState<Insights | null>(null);
  const [resultStepType, setResultStepType] = useState<string | null>(null);
  const [templates, setTemplates] = useState<GuidedTemplate[]>([]);
  const [mode, setMode] = useState<"assistant" | "guided">("assistant");
  const [exporting, setExporting] = useState<"xlsx" | "png" | null>(null);
  const [share, setShare] = useState<ShareCreate | null>(null);

  const sessionRef = useRef<Session | null>(null);
  const sessionPromiseRef = useRef<Promise<Session> | null>(null);
  const streamRef = useRef<EventSource | null>(null);
  const finalAnswerRef = useRef("");
  const bottomRef = useRef<HTMLDivElement | null>(null);

  const handleError = useCallback(
    (caught: unknown) => {
      if (caught instanceof ApiError && caught.status === 401) {
        onSessionExpired();
        return;
      }
      setError(errorMessage(caught));
    },
    [onSessionExpired],
  );

  // 创建会话（StrictMode 双挂载下复用同一个 Promise，避免建两个会话）
  useEffect(() => {
    let cancelled = false;
    if (sessionPromiseRef.current === null) {
      sessionPromiseRef.current = api.createSession(dataset.id);
    }
    sessionPromiseRef.current
      .then((created) => {
        if (cancelled) {
          return;
        }
        sessionRef.current = created;
        setSession(created);
      })
      .catch((caught) => {
        if (!cancelled) {
          handleError(caught);
        }
      });
    return () => {
      cancelled = true;
    };
  }, [dataset.id, handleError]);

  useEffect(() => {
    return () => {
      streamRef.current?.close();
    };
  }, []);

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: "smooth", block: "end" });
  }, [messages, draft, plan]);

  useEffect(() => {
    if (!notice) {
      return;
    }
    const timer = window.setTimeout(() => setNotice(null), 6000);
    return () => window.clearTimeout(timer);
  }, [notice]);

  const refreshTrace = useCallback(
    async (sessionId: string) => {
      try {
        const trace = await api.getTrace(sessionId);
        setTraceItems(trace.items);
      } catch (caught) {
        handleError(caught);
      }
    },
    [handleError],
  );

  const loadTemplates = useCallback(async (sessionId: string, applyMode: boolean) => {
    try {
      const payload = await api.listTemplates(sessionId);
      setTemplates(payload.templates);
      if (applyMode) {
        setMode(payload.mode === "guided" ? "guided" : "assistant");
      }
    } catch {
      // 能力探测失败不阻断对话主链路
    }
  }, []);

  const refreshTemplates = useCallback(
    (sessionId: string) => loadTemplates(sessionId, true),
    [loadTemplates],
  );

  useEffect(() => {
    if (!session) {
      return;
    }
    void refreshTemplates(session.id);
  }, [session, refreshTemplates]);

  // 引导式模式下轮询 LLM 健康状态：恢复后自动切回对话模式
  useEffect(() => {
    if (!session || mode !== "guided") {
      return;
    }
    const timer = window.setInterval(() => {
      api
        .getCapabilities(session.id)
        .then((capabilities) => {
          if (capabilities.llm_available) {
            setMode("assistant");
            setNotice("LLM 已恢复，已自动切回对话模式");
            void refreshTemplates(session.id);
          }
        })
        .catch(() => {
          // 忽略轮询失败，下一轮继续探测
        });
    }, 15000);
    return () => window.clearInterval(timer);
  }, [session, mode, refreshTemplates]);

  const openStream = useCallback(
    (sessionId: string, streamFrom?: number | null) => {
      streamRef.current?.close();
      finalAnswerRef.current = "";
      setDraft("");
      // 从本轮执行的起点接入，避免服务端重放历史事件（旧 done 会立即关闭连接）
      const source = new EventSource(sessionStreamUrl(sessionId, streamFrom));
      streamRef.current = source;

      const on = <T,>(type: string, handler: (data: T) => void) => {
        source.addEventListener(type, (event) => {
          try {
            handler(JSON.parse((event as MessageEvent).data) as T);
          } catch {
            // 忽略无法解析的帧（keepalive 等）
          }
        });
      };

      on<PlanView>("plan_ready", (data) => {
        setPlan(data);
        const initial: Record<string, StepRuntimeState> = {};
        for (const step of data.steps ?? []) {
          initial[step.id] = { status: "pending" };
        }
        setStepStates((previous) => ({ ...initial, ...previous }));
      });

      on<StepStartedData>("step_started", (data) => {
        setStepStates((current) => ({
          ...current,
          [data.step_id]: { ...current[data.step_id], status: "running" },
        }));
      });

      on<StepDoneData>("step_done", (data) => {
        setStepStates((current) => ({
          ...current,
          [data.step_id]: {
            status: data.status,
            durationMs: data.duration_ms,
            rowCount: data.row_count,
            error: data.error,
          },
        }));
      });

      on<ResultData>("result", (data) => {
        setResult({
          columns: data.columns,
          rows: data.rows,
          truncated: data.truncated,
          totalRows: data.total_rows,
        });
        setResultStepType(data.step_type ?? null);
      });

      on<ChartsData>("charts", (data) => {
        if (data.chart) {
          setChart(data.chart);
        }
      });

      on<MessageDeltaData>("message_delta", (data) => {
        if (data.done) {
          finalAnswerRef.current = data.content ?? finalAnswerRef.current;
          setDraft("");
          return;
        }
        finalAnswerRef.current += data.delta;
        setDraft(finalAnswerRef.current);
      });

      on<ErrorData>("error", (data) => {
        setError(data.message);
      });

      on<DoneData>("done", (data) => {
        source.close();
        streamRef.current = null;
        setExecuting(false);
        setInsights(data.insights ?? null);
        const answer = finalAnswerRef.current.trim();
        if (answer) {
          setMessages((current) => [
            ...current,
            { id: localId("assistant"), role: "assistant", content: answer },
          ]);
        }
        finalAnswerRef.current = "";
        setDraft("");
        if (data.notes?.length) {
          setNotice(data.notes.join("；"));
        }
        if (data.status !== "succeeded") {
          setNotice(
            data.status === "cancelled" ? "已取消本次计划" : "分析已结束（存在降级或失败步骤）",
          );
        }
        void refreshTrace(sessionId);
      });

      source.onerror = () => {
        if (source.readyState === EventSource.CLOSED) {
          return;
        }
        setNotice("事件流连接中断，可重新提问或刷新页面重试");
      };
    },
    [refreshTrace],
  );

  async function sendMessage(text: string) {
    const content = text.trim();
    const current = sessionRef.current;
    if (!content || !current || busy) {
      return;
    }
    setInput("");
    setError(null);
    setNotice(null);
    setBusy(true);
    setPlan(null);
    setStepStates({});
    setChart(null);
    setResult(null);
    setResultStepType(null);
    setInsights(null);
    setShare(null);
    setTraceItems([]);
    setMessages((existing) => [
      ...existing,
      { id: localId("user"), role: "user", content },
    ]);
    try {
      const response = await api.sendMessage(current.id, content);
      if (response.plan) {
        setPlan(response.plan);
        const initial: Record<string, StepRuntimeState> = {};
        for (const step of response.plan.steps) {
          initial[step.id] = { status: "pending" };
        }
        setStepStates(initial);
      } else if (response.job_id) {
        setExecuting(true);
        openStream(current.id, response.stream_from);
      }
      if (response.notes?.length) {
        setNotice(response.notes.join("；"));
      }
      if (response.degraded) {
        setMode("guided");
        // 保留引导式模式展示，仅刷新模板列表；恢复探测由 capabilities 轮询负责
        void loadTemplates(current.id, false);
      }
    } catch (caught) {
      handleError(caught);
    } finally {
      setBusy(false);
    }
  }

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    await sendMessage(input);
  }

  async function runGuidedTemplate(template: GuidedTemplate) {
    const current = sessionRef.current;
    if (!current || busy || executing) {
      return;
    }
    setError(null);
    setNotice(null);
    setBusy(true);
    setPlan(null);
    setStepStates({});
    setChart(null);
    setResult(null);
    setResultStepType(null);
    setInsights(null);
    setShare(null);
    setTraceItems([]);
    setMode("guided");
    setMessages((existing) => [
      ...existing,
      { id: localId("user"), role: "user", content: template.question },
    ]);
    try {
      const response = await api.runTemplate(current.id, template.id);
      if (response.plan) {
        setPlan(response.plan);
        const initial: Record<string, StepRuntimeState> = {};
        for (const step of response.plan.steps) {
          initial[step.id] = { status: "pending" };
        }
        setStepStates(initial);
      } else if (response.job_id) {
        setExecuting(true);
        openStream(current.id);
      }
      if (response.notes?.length) {
        setNotice(response.notes.join("；"));
      }
    } catch (caught) {
      handleError(caught);
    } finally {
      setBusy(false);
    }
  }

  async function handleExport(format: "xlsx" | "png") {
    const current = sessionRef.current;
    if (!current || exporting) {
      return;
    }
    setExporting(format);
    setError(null);
    try {
      const { blob, filename } = await api.exportSession(current.id, format);
      saveBlob(blob, filename);
      setNotice(format === "xlsx" ? "已导出分析结果 Excel" : "已导出图表 PNG");
    } catch (caught) {
      handleError(caught);
    } finally {
      setExporting(null);
    }
  }

  async function handleShare() {
    const current = sessionRef.current;
    if (!current) {
      return;
    }
    try {
      const created = await api.createShare(current.id);
      setShare(created);
      const url = `${window.location.origin}${created.url}`;
      try {
        await navigator.clipboard.writeText(url);
        setNotice(`分享链接已复制：${url}`);
      } catch {
        setNotice(`分享链接：${url}`);
      }
    } catch (caught) {
      handleError(caught);
    }
  }

  async function confirmPlan() {
    const current = sessionRef.current;
    if (!current || !plan || busy) {
      return;
    }
    setBusy(true);
    setError(null);
    try {
      const result = await api.confirmPlan(current.id, plan.id, true);
      setPlan({ ...plan, status: "confirmed" });
      setExecuting(true);
      openStream(current.id, result.stream_from);
    } catch (caught) {
      handleError(caught);
    } finally {
      setBusy(false);
    }
  }

  async function cancelPlan() {
    const current = sessionRef.current;
    if (!current || !plan) {
      return;
    }
    try {
      await api.confirmPlan(current.id, plan.id, false);
      setPlan(null);
      setStepStates({});
      setNotice("已取消本次分析计划");
    } catch (caught) {
      handleError(caught);
    }
  }

  async function togglePreview() {
    const current = sessionRef.current;
    if (!current) {
      return;
    }
    try {
      const updated = await api.updateSession(current.id, !current.preview_enabled);
      setSession(updated);
      sessionRef.current = updated;
    } catch (caught) {
      handleError(caught);
    }
  }

  const planSteps: PlanStepView[] = plan?.steps ?? [];

  return (
    <div className="app-shell chat-shell">
      <header className="topbar">
        <div className="topbar-left">
          <button type="button" className="btn-text back-button" onClick={onBack}>
            ← 数据集
          </button>
          <div className="brand">
            <span className="brand-mark" aria-hidden="true">
              <svg viewBox="0 0 32 32" width="22" height="22" fill="none">
                <path d="M8 6.5h12.5L25 11v14.5H8z" stroke="currentColor" strokeWidth="1.8" strokeLinejoin="round" />
                <path d="M13 12v9m0 0 6-2.5M13 21l6 2.5M19 12v9" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" />
              </svg>
            </span>
            <span className="brand-text">
              <span className="brand-name">{dataset.name}</span>
              <span className="brand-tag">
                {dataset.row_count.toLocaleString("zh-CN")} 行 · v{dataset.version} 快照
              </span>
            </span>
          </div>
        </div>
        <div className="topbar-right">
          <label className="preview-toggle" title="关闭后跳过确认直接执行；洞察类计划仍会强制预览一次">
            <span>步骤预览</span>
            <button
              type="button"
              role="switch"
              aria-checked={session?.preview_enabled ?? true}
              className={`switch${session?.preview_enabled ? " is-on" : ""}`}
              onClick={togglePreview}
              disabled={!session}
            >
              <span className="switch-knob" />
            </button>
          </label>
          <button
            type="button"
            className="btn-text"
            onClick={() => void handleShare()}
            disabled={!session}
            title="生成只读分享链接（回放视图）"
          >
            分享
          </button>
          <span className="user-avatar" aria-hidden="true">
            {user.display_name.slice(0, 1).toUpperCase()}
          </span>
          <span className="user-name">{user.display_name}</span>
          <button type="button" className="btn-text" onClick={onLogout}>
            退出
          </button>
        </div>
      </header>

      <div className={`chat-workspace${traceOpen ? " with-trace" : ""}`}>
        <main className="chat-main">
          {error ? (
            <div className="error-banner" role="alert">
              <span>{error}</span>
              <button type="button" aria-label="关闭" onClick={() => setError(null)}>
                ×
              </button>
            </div>
          ) : null}
          {notice ? <div className="notice-banner">{notice}</div> : null}

          <div className="chat-scroll">
            {messages.length === 0 && !draft ? (
              <div className="chat-intro">
                <h2>直接提问，拿到可核对的答案</h2>
                <p>
                  画像已就绪：时间列「月份」、类别列「区域 / 渠道 / 产品」、指标「收入 / 订单数」。
                  每个回答都会附带推导轨迹，逐步可回看。
                </p>
                <div className="suggestion-row">
                  {SUGGESTIONS.map((suggestion) => (
                    <button
                      type="button"
                      className="suggestion-chip"
                      key={suggestion}
                      onClick={() => void sendMessage(suggestion)}
                    >
                      {suggestion}
                    </button>
                  ))}
                </div>
              </div>
            ) : null}

            {messages.map((message) => (
              <article className={`chat-message ${message.role}`} key={message.id}>
                <span className="message-avatar" aria-hidden="true">
                  {message.role === "user" ? user.display_name.slice(0, 1).toUpperCase() : "AI"}
                </span>
                <div className="message-bubble">{message.content}</div>
              </article>
            ))}

            {plan && plan.status === "pending_confirmation" ? (
              <PlanPreview
                plan={plan}
                stepStates={stepStates}
                executing={executing}
                onConfirm={() => void confirmPlan()}
                onCancel={() => void cancelPlan()}
              />
            ) : null}

            {executing || draft ? (
              <article className="chat-message assistant">
                <span className="message-avatar" aria-hidden="true">
                  AI
                </span>
                <div className="message-bubble">
                  {draft ? (
                    <span className="streaming-text">{draft}</span>
                  ) : (
                    <Spinner label="正在执行分析计划…" />
                  )}
                </div>
              </article>
            ) : null}

            {chart || result ? (
              <section className="result-card">
                <header className="result-head">
                  <h3>{resultStepType === "attribute" ? "证据表与贡献瀑布" : "分析结果"}</h3>
                  {chart ? (
                    <span className="meta-chip">
                      {chart.type === "waterfall"
                        ? "贡献瀑布图"
                        : chart.type === "line"
                          ? "趋势图"
                          : "对比图"}
                    </span>
                  ) : null}
                </header>
                {chart ? <ChartView chart={chart} /> : null}
                {result ? (
                  <ResultTable
                    columns={result.columns}
                    rows={result.rows}
                    truncated={result.truncated}
                    totalRows={result.totalRows}
                  />
                ) : null}
                <footer className="result-actions">
                  <button
                    type="button"
                    className="btn-text"
                    onClick={() => void handleExport("xlsx")}
                    disabled={exporting !== null}
                  >
                    {exporting === "xlsx" ? "导出中…" : "导出 Excel"}
                  </button>
                  {chart ? (
                    <button
                      type="button"
                      className="btn-text"
                      onClick={() => void handleExport("png")}
                      disabled={exporting !== null}
                    >
                      {exporting === "png" ? "导出中…" : "导出 PNG"}
                    </button>
                  ) : null}
                  {!traceOpen ? (
                    <button type="button" className="btn-text" onClick={() => setTraceOpen(true)}>
                      查看推导轨迹
                    </button>
                  ) : null}
                </footer>
              </section>
            ) : null}

            {plan && plan.notes?.length ? (
              <p className="plan-notes">说明：{plan.notes.join("；")}</p>
            ) : null}

            {insights?.attribution ? (
              <section className="insight-card" aria-label="归因洞察">
                <header className="insight-head">
                  <h3>归因洞察 · {insights.attribution.metric}</h3>
                  <span className="meta-chip">对比 {insights.attribution.period}</span>
                </header>
                <div className="dimension-ranking">
                  {insights.attribution.dimension_ranking.slice(0, 3).map((item) => (
                    <div className="ranking-row" key={item.dimension}>
                      <span className="ranking-name">{item.dimension}</span>
                      <span className="ranking-bar">
                        <span
                          className="ranking-fill"
                          style={{ width: `${Math.max(4, item.importance * 100)}%` }}
                        />
                      </span>
                      <span className="ranking-text">
                        集中度 {formatPercent(item.importance, 0)}
                        {item.top_member ? ` · top 成员 ${item.top_member}` : ""}
                      </span>
                    </div>
                  ))}
                </div>
                {insights.attribution.notes.length ? (
                  <ul className="insight-notes">
                    {insights.attribution.notes.slice(0, 4).map((note) => (
                      <li key={note}>{note}</li>
                    ))}
                  </ul>
                ) : null}
                <p className="insight-meta">
                  可加性口径 · 带符号贡献度 = Δᵢ / Σ|Δᵢ| · 总变化{" "}
                  {formatNumber(insights.attribution.total_delta)}
                </p>
              </section>
            ) : null}

            {insights?.anomaly && !insights.attribution ? (
              <section className="insight-card" aria-label="异动结论">
                <header className="insight-head">
                  <h3>异动结论</h3>
                  <span className="meta-chip">
                    {insights.anomaly.period_count} 个周期
                  </span>
                </header>
                <p className="insight-conclusion">{insights.anomaly.conclusion}</p>
                {insights.anomaly.notes.length ? (
                  <ul className="insight-notes">
                    {insights.anomaly.notes.slice(0, 4).map((note) => (
                      <li key={note}>{note}</li>
                    ))}
                  </ul>
                ) : null}
              </section>
            ) : null}

            {insights?.suggestions?.length ? (
              <div className="drill-suggestions">
                <span className="drill-label">下钻建议</span>
                {insights.suggestions.map((suggestion) => (
                  <button
                    type="button"
                    className="suggestion-chip"
                    key={suggestion}
                    onClick={() => void sendMessage(suggestion)}
                    disabled={busy || executing}
                  >
                    {suggestion}
                  </button>
                ))}
              </div>
            ) : null}

            {mode === "guided" && templates.length ? (
              <section className="guided-panel" aria-label="引导式模板">
                <header className="guided-head">
                  <h3>引导式分析模板</h3>
                  <p>
                    LLM 暂不可用。以下模板直接映射为确定性分析计划，不经过模型，
                    全链路可出结果与图表；模型恢复后会自动切回对话模式。
                  </p>
                </header>
                <div className="guided-grid">
                  {templates.map((template) => (
                    <button
                      type="button"
                      className="guided-card"
                      key={template.id}
                      onClick={() => void runGuidedTemplate(template)}
                      disabled={busy || executing}
                    >
                      <span className="guided-kind">
                        {GUIDED_KIND_LABELS[template.kind] ?? template.kind}
                      </span>
                      <strong>{template.title}</strong>
                      <span className="guided-desc">{template.description}</span>
                    </button>
                  ))}
                </div>
              </section>
            ) : null}

            {share ? (
              <p className="share-line">
                只读分享链接：
                <a href={share.url} target="_blank" rel="noreferrer">
                  {`${window.location.origin}${share.url}`}
                </a>
              </p>
            ) : null}

            <div ref={bottomRef} />
          </div>

          <form className="chat-input-row" onSubmit={handleSubmit}>
            <input
              value={input}
              onChange={(event) => setInput(event.target.value)}
              placeholder="例如：上月各渠道收入占比"
              maxLength={2000}
              disabled={!session || busy || executing}
              aria-label="输入问题"
            />
            <button
              type="submit"
              className="btn-primary chat-send"
              disabled={!session || busy || executing || !input.trim()}
            >
              发送
            </button>
          </form>
          <p className="chat-footnote">
            数据仅本人可见 · 回答基于聚合结果生成，原始数据行不会进入模型上下文 · 会话创建于{" "}
            {formatDateTime(session?.created_at)}
          </p>
        </main>

        {traceOpen ? (
          <TracePanel
            steps={planSteps}
            items={traceItems}
            states={stepStates}
            onClose={() => setTraceOpen(false)}
          />
        ) : null}
      </div>
    </div>
  );
}
