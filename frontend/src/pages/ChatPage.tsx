import { useCallback, useEffect, useRef, useState } from "react";
import type { FormEvent } from "react";

import { ApiError, api, errorMessage, sessionStreamUrl } from "../api/client";
import { ChartView } from "../components/ChartView";
import { PlanPreview } from "../components/PlanPreview";
import { ResultTable } from "../components/ResultTable";
import { Spinner } from "../components/Spinner";
import { TracePanel } from "../components/TracePanel";
import type {
  ChartSpec,
  Dataset,
  PlanStepView,
  PlanView,
  Session,
  StepRuntimeState,
  TraceItem,
  User,
} from "../types";
import { formatDateTime } from "../utils";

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
}

interface ErrorData {
  message: string;
}

const SUGGESTIONS = ["上月各渠道收入占比", "各区域收入", "总收入是多少"];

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
                  <h3>分析结果</h3>
                  {chart ? <span className="meta-chip">{chart.type === "line" ? "趋势图" : "对比图"}</span> : null}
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
                {!traceOpen ? (
                  <button type="button" className="btn-text" onClick={() => setTraceOpen(true)}>
                    查看推导轨迹
                  </button>
                ) : null}
              </section>
            ) : null}

            {plan && plan.notes?.length ? (
              <p className="plan-notes">说明：{plan.notes.join("；")}</p>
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
