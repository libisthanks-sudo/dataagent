import type { Dataset } from "../types";
import { formatBytes, formatDateTime } from "../utils";

interface DatasetListProps {
  datasets: Dataset[];
  selectedId: string | null;
  loading: boolean;
  onSelect: (id: string) => void;
}

export function DatasetList({ datasets, selectedId, loading, onSelect }: DatasetListProps) {
  if (loading) {
    return (
      <div className="list-placeholder">
        <span className="spinner" aria-hidden="true" />
        <span>加载数据集…</span>
      </div>
    );
  }

  if (datasets.length === 0) {
    return (
      <div className="list-placeholder">
        <div className="placeholder-mark" aria-hidden="true">
          <svg viewBox="0 0 24 24" width="20" height="20" fill="none">
            <path
              d="M4 6.5A1.5 1.5 0 0 1 5.5 5h13A1.5 1.5 0 0 1 20 6.5v11a1.5 1.5 0 0 1-1.5 1.5h-13A1.5 1.5 0 0 1 4 17.5v-11Z"
              stroke="currentColor"
              strokeWidth="1.6"
            />
            <path d="M8 9h8M8 12h8M8 15h4" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" />
          </svg>
        </div>
        <p>还没有数据集，上传一份 Excel 开始吧</p>
      </div>
    );
  }

  return (
    <ul className="dataset-list">
      {datasets.map((dataset) => (
        <li key={dataset.id}>
          <button
            type="button"
            className={`dataset-card${dataset.id === selectedId ? " is-active" : ""}`}
            onClick={() => onSelect(dataset.id)}
          >
            <span className={`file-chip file-${dataset.file_type}`}>{dataset.file_type.toUpperCase()}</span>
            <span className="dataset-card-body">
              <span className="dataset-card-name" title={dataset.name}>
                {dataset.name}
              </span>
              <span className="dataset-card-meta">
                {dataset.row_count.toLocaleString("zh-CN")} 行 · {dataset.table_count} 表 ·{" "}
                {formatBytes(dataset.size_bytes)}
              </span>
              <span className="dataset-card-time">{formatDateTime(dataset.created_at)}</span>
            </span>
            <span className={`status-dot status-${dataset.status}`} title={dataset.status} />
          </button>
        </li>
      ))}
    </ul>
  );
}
