import type {
  Dataset,
  DatasetList,
  MessageCreated,
  Profile,
  Session,
  SessionDetail,
  TraceItem,
  UploadResult,
  User,
} from "../types";

const API_BASE = "/api";

export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly details: Record<string, unknown>;

  constructor(
    message: string,
    status: number,
    code = "UNKNOWN",
    details: Record<string, unknown> = {},
  ) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.details = details;
  }
}

interface ErrorEnvelope {
  error?: { code?: string; message?: string; details?: Record<string, unknown> };
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(`${API_BASE}${path}`, {
    credentials: "include",
    ...init,
  });

  if (response.status === 204) {
    return undefined as T;
  }

  const text = await response.text();
  let payload: unknown = null;
  if (text) {
    try {
      payload = JSON.parse(text);
    } catch {
      payload = null;
    }
  }

  if (!response.ok) {
    const envelope = (payload ?? {}) as ErrorEnvelope;
    throw new ApiError(
      envelope.error?.message ?? `请求失败（HTTP ${response.status}）`,
      response.status,
      envelope.error?.code ?? "HTTP_ERROR",
      envelope.error?.details ?? {},
    );
  }

  return payload as T;
}

export const api = {
  me: () => request<User>("/auth/me"),

  login: (email: string, password: string) =>
    request<User>("/auth/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ email, password }),
    }),

  logout: () => request<void>("/auth/logout", { method: "POST" }),

  listDatasets: () => request<DatasetList>("/datasets"),

  getDataset: (id: string) => request<Dataset>(`/datasets/${id}`),

  getProfile: (id: string) => request<Profile>(`/datasets/${id}/profile`),

  uploadDataset: (file: File, name?: string) => {
    const form = new FormData();
    form.append("file", file);
    if (name) {
      form.append("name", name);
    }
    return request<UploadResult>("/datasets", { method: "POST", body: form });
  },

  deleteDataset: (id: string) => request<void>(`/datasets/${id}`, { method: "DELETE" }),

  createSession: (datasetId: string, title?: string) =>
    request<Session>("/sessions", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ dataset_id: datasetId, title }),
    }),

  getSession: (id: string) => request<SessionDetail>(`/sessions/${id}`),

  updateSession: (id: string, previewEnabled: boolean) =>
    request<Session>(`/sessions/${id}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ preview_enabled: previewEnabled }),
    }),

  sendMessage: (sessionId: string, text: string) =>
    request<MessageCreated>(`/sessions/${sessionId}/messages`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text }),
    }),

  confirmPlan: (sessionId: string, planId: string, approved: boolean) =>
    request<{
      status: string;
      plan_id: string;
      job_id?: string | null;
      stream_from?: number | null;
    }>(`/sessions/${sessionId}/plans/${planId}/confirm`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ approved }),
    }),

  getTrace: (sessionId: string) =>
    request<{ session_id: string; dataset_version: number; items: TraceItem[] }>(
      `/sessions/${sessionId}/trace`,
    ),
};

/**
 * SSE 地址。``afterSeq`` 是本次执行的事件起点（服务端返回的 stream_from）：
 * 不传游标时服务端会从 0 重放整段会话，多轮对话会先遇到上一轮的 done 而立即关闭。
 */
export function sessionStreamUrl(sessionId: string, afterSeq?: number | null): string {
  const url = `${API_BASE}/sessions/${sessionId}/stream`;
  if (typeof afterSeq === "number" && afterSeq > 0) {
    return `${url}?last_event_id=${afterSeq}`;
  }
  return url;
}

export function errorMessage(error: unknown): string {
  if (error instanceof ApiError) {
    return error.message;
  }
  if (error instanceof Error) {
    return error.message;
  }
  return "发生未知错误，请稍后重试";
}
