import { useRef, useState } from "react";
import type { ChangeEvent, DragEvent } from "react";

import { MAX_UPLOAD_BYTES, formatBytes } from "../utils";

interface UploadZoneProps {
  uploading: boolean;
  onUpload: (file: File) => void;
}

const ACCEPT = ".xlsx,.csv";

export function UploadZone({ uploading, onUpload }: UploadZoneProps) {
  const inputRef = useRef<HTMLInputElement>(null);
  const [dragging, setDragging] = useState(false);
  const [hint, setHint] = useState<string | null>(null);

  function pick(file: File | undefined) {
    setHint(null);
    if (!file) {
      return;
    }
    const lower = file.name.toLowerCase();
    if (!lower.endsWith(".xlsx") && !lower.endsWith(".csv")) {
      setHint("仅支持 .xlsx 与 .csv 文件");
      return;
    }
    if (file.size > MAX_UPLOAD_BYTES) {
      setHint(`文件超过 ${formatBytes(MAX_UPLOAD_BYTES)} 上限`);
      return;
    }
    onUpload(file);
  }

  function handleChange(event: ChangeEvent<HTMLInputElement>) {
    pick(event.target.files?.[0]);
    event.target.value = "";
  }

  function handleDrop(event: DragEvent<HTMLDivElement>) {
    event.preventDefault();
    setDragging(false);
    if (uploading) {
      return;
    }
    pick(event.dataTransfer.files?.[0]);
  }

  return (
    <div
      className={`upload-zone${dragging ? " is-dragging" : ""}${uploading ? " is-busy" : ""}`}
      onDragOver={(event) => {
        event.preventDefault();
        setDragging(true);
      }}
      onDragLeave={() => setDragging(false)}
      onDrop={handleDrop}
      onClick={() => {
        if (!uploading) {
          inputRef.current?.click();
        }
      }}
      role="button"
      tabIndex={0}
      onKeyDown={(event) => {
        if (event.key === "Enter" || event.key === " ") {
          event.preventDefault();
          inputRef.current?.click();
        }
      }}
    >
      <input
        ref={inputRef}
        type="file"
        accept={ACCEPT}
        hidden
        onChange={handleChange}
        disabled={uploading}
      />
      <div className="upload-icon" aria-hidden="true">
        <svg viewBox="0 0 24 24" width="22" height="22" fill="none">
          <path
            d="M12 16V4m0 0 4 4m-4-4L8 8M4 15v3a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-3"
            stroke="currentColor"
            strokeWidth="1.8"
            strokeLinecap="round"
            strokeLinejoin="round"
          />
        </svg>
      </div>
      <p className="upload-title">{uploading ? "正在解析并生成画像…" : "拖拽文件到此处，或点击上传"}</p>
      <p className="upload-sub">支持 .xlsx / .csv，单文件 ≤ 50MB，自动识别多 Sheet</p>
      {hint ? <p className="upload-hint">{hint}</p> : null}
      {uploading ? <div className="upload-progress" aria-hidden="true" /> : null}
    </div>
  );
}
