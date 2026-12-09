import type { Dataset, Profile } from "../types";
import { formatBytes, formatDateTime } from "../utils";
import { ProfilePanel } from "./ProfilePanel";
import { Spinner } from "./Spinner";

interface DatasetDetailProps {
  dataset: Dataset;
  profile: Profile | null;
  loadingProfile: boolean;
  deleting: boolean;
  onDelete: () => void;
  onOpenChat: () => void;
}

export function DatasetDetail({
  dataset,
  profile,
  loadingProfile,
  deleting,
  onDelete,
  onOpenChat,
}: DatasetDetailProps) {
  const report = dataset.parse_report ?? {};

  return (
    <article className="detail">
      <header className="detail-head">
        <div>
          <div className="detail-title-row">
            <h2>{dataset.name}</h2>
            <span className={`file-chip file-${dataset.file_type}`}>
              {dataset.file_type.toUpperCase()}
            </span>
            <span className="version-badge">v{dataset.version}</span>
          </div>
          <p className="detail-sub">
            {dataset.original_filename} · {formatBytes(dataset.size_bytes)} · 上传于{" "}
            {formatDateTime(dataset.created_at)}
          </p>
        </div>
        <div className="detail-actions">
          <button type="button" className="btn-primary btn-chat" onClick={onOpenChat}>
            开始问数
          </button>
          <button type="button" className="btn-ghost-danger" onClick={onDelete} disabled={deleting}>
            {deleting ? "删除中…" : "删除数据集"}
          </button>
        </div>
      </header>

      <div className="meta-chips">
        <span className="meta-chip">{dataset.row_count.toLocaleString("zh-CN")} 行</span>
        <span className="meta-chip">{dataset.table_count} 张表</span>
        {report.file_type ? <span className="meta-chip">{report.file_type.toUpperCase()}</span> : null}
        {report.encoding ? <span className="meta-chip">编码 {report.encoding}</span> : null}
        <span className="meta-chip">画像 {formatDateTime(profile?.generated_at)}</span>
      </div>

      {loadingProfile ? (
        <div className="panel-loading">
          <Spinner label="正在读取列画像…" />
        </div>
      ) : profile ? (
        <ProfilePanel dataset={dataset} profile={profile} />
      ) : (
        <p className="muted">画像暂不可用</p>
      )}
    </article>
  );
}
