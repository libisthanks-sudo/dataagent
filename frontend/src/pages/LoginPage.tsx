import { useState } from "react";
import type { FormEvent } from "react";

import { api, errorMessage } from "../api/client";
import type { User } from "../types";

interface LoginPageProps {
  onLogin: (user: User) => void;
}

export function LoginPage({ onLogin }: LoginPageProps) {
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (submitting) {
      return;
    }
    setError(null);
    setSubmitting(true);
    try {
      const user = await api.login(email, password);
      onLogin(user);
    } catch (caught) {
      setError(errorMessage(caught));
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <div className="login-shell">
      <div className="login-hero">
        <div className="brand brand-large">
          <span className="brand-mark" aria-hidden="true">
            <svg viewBox="0 0 32 32" width="28" height="28" fill="none">
              <path
                d="M8 6.5h12.5L25 11v14.5H8z"
                stroke="currentColor"
                strokeWidth="1.8"
                strokeLinejoin="round"
              />
              <path d="M13 12v9m0 0 6-2.5M13 21l6 2.5M19 12v9" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" />
            </svg>
          </span>
          <span className="brand-text">
            <span className="brand-name">dataagent</span>
            <span className="brand-tag">对话式 Excel 分析助手</span>
          </span>
        </div>
        <h1>
          把一份 Excel
          <br />
          直接问出结论
        </h1>
        <p className="login-hero-copy">
          上传文件，自动解析多 Sheet、识别列级语义与指标口径，
          为「为什么这个数变了」的异动归因打好可信底座。
        </p>
        <ul className="login-hero-points">
          <li>
            <span className="point-dot" /> 列级语义识别：时间 / 类别 / 指标 / 标识
          </li>
          <li>
            <span className="point-dot" /> 指标口径与业务同义词自动标注
          </li>
          <li>
            <span className="point-dot" /> 文件级隔离，数据默认仅本人可见
          </li>
        </ul>
      </div>

      <div className="login-card-wrap">
        <form className="login-card" onSubmit={handleSubmit}>
          <h2>登录</h2>
          <p className="login-sub">使用内部账号进入工作台</p>

          <label className="field">
            <span>邮箱</span>
            <input
              type="email"
              autoComplete="username"
              required
              value={email}
              onChange={(event) => setEmail(event.target.value)}
              placeholder="you@company.com"
            />
          </label>

          <label className="field">
            <span>密码</span>
            <input
              type="password"
              autoComplete="current-password"
              required
              value={password}
              onChange={(event) => setPassword(event.target.value)}
              placeholder="请输入密码"
            />
          </label>

          {error ? <div className="form-error">{error}</div> : null}

          <button type="submit" className="btn-primary" disabled={submitting}>
            {submitting ? "登录中…" : "登录"}
          </button>
          <p className="login-footnote">内部工具 · 账号由管理员创建</p>
        </form>
      </div>
    </div>
  );
}
