import { useEffect, useState } from "react";

import { api } from "./api/client";
import { ChatPage } from "./pages/ChatPage";
import { DatasetsPage } from "./pages/DatasetsPage";
import { LoginPage } from "./pages/LoginPage";
import { SharePage } from "./pages/SharePage";
import type { Dataset, User } from "./types";

const IS_SHARE_VIEW = window.location.pathname.startsWith("/share/");

export default function App() {
  const [user, setUser] = useState<User | null>(null);
  const [checking, setChecking] = useState(true);
  const [chatDataset, setChatDataset] = useState<Dataset | null>(null);

  useEffect(() => {
    if (IS_SHARE_VIEW) {
      return;
    }
    let cancelled = false;
    api
      .me()
      .then((current) => {
        if (!cancelled) {
          setUser(current);
        }
      })
      .catch(() => {
        if (!cancelled) {
          setUser(null);
        }
      })
      .finally(() => {
        if (!cancelled) {
          setChecking(false);
        }
      });
    return () => {
      cancelled = true;
    };
  }, []);

  async function handleLogout() {
    try {
      await api.logout();
    } catch {
      // 会话可能已过期；无论如何回到登录页
    } finally {
      setUser(null);
      setChatDataset(null);
    }
  }

  function handleSessionExpired() {
    setUser(null);
    setChatDataset(null);
  }

  if (IS_SHARE_VIEW) {
    return <SharePage />;
  }

  if (checking) {
    return (
      <div className="splash">
        <div className="brand brand-large">
          <span className="brand-mark" aria-hidden="true">
            <svg viewBox="0 0 32 32" width="28" height="28" fill="none">
              <path d="M8 6.5h12.5L25 11v14.5H8z" stroke="currentColor" strokeWidth="1.8" strokeLinejoin="round" />
              <path d="M13 12v9m0 0 6-2.5M13 21l6 2.5M19 12v9" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" />
            </svg>
          </span>
          <span className="brand-text">
            <span className="brand-name">dataagent</span>
            <span className="brand-tag">对话式 Excel 分析助手</span>
          </span>
        </div>
        <span className="spinner" aria-hidden="true" />
      </div>
    );
  }

  if (!user) {
    return <LoginPage onLogin={setUser} />;
  }

  if (chatDataset) {
    return (
      <ChatPage
        user={user}
        dataset={chatDataset}
        onBack={() => setChatDataset(null)}
        onLogout={handleLogout}
        onSessionExpired={handleSessionExpired}
      />
    );
  }

  return (
    <DatasetsPage
      user={user}
      onLogout={handleLogout}
      onSessionExpired={handleSessionExpired}
      onOpenChat={setChatDataset}
    />
  );
}
