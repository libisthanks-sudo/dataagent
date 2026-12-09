import { useCallback, useEffect, useRef, useState } from "react";

import { ApiError, api, errorMessage } from "../api/client";
import { DatasetDetail } from "../components/DatasetDetail";
import { DatasetList } from "../components/DatasetList";
import { Spinner } from "../components/Spinner";
import { UploadZone } from "../components/UploadZone";
import type { Dataset, Profile, User } from "../types";

interface DatasetsPageProps {
  user: User;
  onLogout: () => void;
  onSessionExpired: () => void;
  onOpenChat: (dataset: Dataset) => void;
}

export function DatasetsPage({
  user,
  onLogout,
  onSessionExpired,
  onOpenChat,
}: DatasetsPageProps) {
  const [datasets, setDatasets] = useState<Dataset[]>([]);
  const [listLoading, setListLoading] = useState(true);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [detail, setDetail] = useState<Dataset | null>(null);
  const [profile, setProfile] = useState<Profile | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [uploading, setUploading] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const requestRef = useRef(0);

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

  const loadDetail = useCallback(
    async (id: string) => {
      const requestId = ++requestRef.current;
      setDetailLoading(true);
      setDetail(null);
      setProfile(null);
      try {
        const [dataset, datasetProfile] = await Promise.all([
          api.getDataset(id),
          api.getProfile(id),
        ]);
        if (requestRef.current !== requestId) {
          return;
        }
        setDetail(dataset);
        setProfile(datasetProfile);
      } catch (caught) {
        if (requestRef.current === requestId) {
          handleError(caught);
        }
      } finally {
        if (requestRef.current === requestId) {
          setDetailLoading(false);
        }
      }
    },
    [handleError],
  );

  useEffect(() => {
    let cancelled = false;
    api
      .listDatasets()
      .then((result) => {
        if (cancelled) {
          return;
        }
        setDatasets(result.items);
        if (result.items.length > 0) {
          const first = result.items[0];
          setSelectedId(first.id);
          void loadDetail(first.id);
        }
      })
      .catch((caught) => {
        if (!cancelled) {
          handleError(caught);
        }
      })
      .finally(() => {
        if (!cancelled) {
          setListLoading(false);
        }
      });
    return () => {
      cancelled = true;
    };
  }, [handleError, loadDetail]);

  useEffect(() => {
    if (!notice) {
      return;
    }
    const timer = window.setTimeout(() => setNotice(null), 5000);
    return () => window.clearTimeout(timer);
  }, [notice]);

  function selectDataset(id: string) {
    if (id === selectedId) {
      return;
    }
    setSelectedId(id);
    setError(null);
    void loadDetail(id);
  }

  async function handleUpload(file: File) {
    setError(null);
    setUploading(true);
    try {
      const result = await api.uploadDataset(file);
      setDatasets((current) => [result.dataset, ...current.filter((item) => item.id !== result.dataset.id)]);
      setSelectedId(result.dataset.id);
      setDetail(result.dataset);
      setProfile(result.profile);
      setNotice(`「${result.dataset.name}」解析完成，画像已就绪`);
    } catch (caught) {
      handleError(caught);
    } finally {
      setUploading(false);
    }
  }

  async function handleDelete() {
    if (!detail || deleting) {
      return;
    }
    const confirmed = window.confirm(
      `确定删除数据集「${detail.name}」？原始文件与画像快照将一并删除，且不可恢复。`,
    );
    if (!confirmed) {
      return;
    }
    setDeleting(true);
    setError(null);
    try {
      await api.deleteDataset(detail.id);
      const remaining = datasets.filter((item) => item.id !== detail.id);
      setDatasets(remaining);
      setSelectedId(null);
      setDetail(null);
      setProfile(null);
      setNotice("数据集已删除");
      if (remaining.length > 0) {
        setSelectedId(remaining[0].id);
        void loadDetail(remaining[0].id);
      }
    } catch (caught) {
      handleError(caught);
    } finally {
      setDeleting(false);
    }
  }

  return (
    <div className="app-shell">
      <header className="topbar">
        <div className="brand">
          <span className="brand-mark" aria-hidden="true">
            <svg viewBox="0 0 32 32" width="22" height="22" fill="none">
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
            <span className="brand-tag">Excel 智能分析</span>
          </span>
        </div>
        <div className="topbar-right">
          <span className="user-avatar" aria-hidden="true">
            {user.display_name.slice(0, 1).toUpperCase()}
          </span>
          <span className="user-name">{user.display_name}</span>
          <button type="button" className="btn-text" onClick={onLogout}>
            退出
          </button>
        </div>
      </header>

      <main className="workspace">
        <aside className="sidebar">
          <UploadZone uploading={uploading} onUpload={handleUpload} />
          <div className="sidebar-head">
            <h2>数据集</h2>
            <span className="count-badge">{datasets.length}</span>
          </div>
          <DatasetList
            datasets={datasets}
            selectedId={selectedId}
            loading={listLoading}
            onSelect={selectDataset}
          />
        </aside>

        <section className="content">
          {error ? (
            <div className="error-banner" role="alert">
              <span>{error}</span>
              <button type="button" aria-label="关闭" onClick={() => setError(null)}>
                ×
              </button>
            </div>
          ) : null}
          {notice ? <div className="notice-banner">{notice}</div> : null}

          {detail ? (
            <DatasetDetail
              dataset={detail}
              profile={profile}
              loadingProfile={detailLoading || profile === null}
              deleting={deleting}
              onDelete={handleDelete}
              onOpenChat={() => onOpenChat(detail)}
            />
          ) : detailLoading || selectedId ? (
            <div className="panel-loading">
              <Spinner label="正在加载数据集…" />
            </div>
          ) : (
            <EmptyState />
          )}
        </section>
      </main>
    </div>
  );
}

function EmptyState() {
  return (
    <div className="empty-state">
      <div className="empty-illustration" aria-hidden="true">
        <span className="sheet sheet-back" />
        <span className="sheet sheet-front">
          <span className="sheet-line" />
          <span className="sheet-line short" />
          <span className="sheet-line" />
        </span>
        <span className="empty-spark">✦</span>
      </div>
      <h2>上传一份 Excel，先看清数据</h2>
      <p>
        自动解析多 Sheet、识别表头与类型，生成列级语义画像：
        哪些是时间、哪些是类别、哪个指标可以求和。
      </p>
      <ol className="empty-steps">
        <li>
          <span className="step-index">1</span>
          拖拽 .xlsx / .csv 上传
        </li>
        <li>
          <span className="step-index">2</span>
          自动完成列画像与口径标注
        </li>
        <li>
          <span className="step-index">3</span>
          基于可信画像开始问数（下一阶段）
        </li>
      </ol>
    </div>
  );
}
