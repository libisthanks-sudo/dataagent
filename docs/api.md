# dataagent REST 契约 v1（冻结）

> 状态：**v1 冻结**（P0 第 1 周）。前端与 QA 以本文件为基线；变更需在本 issue 上说明并在此记录。
> 实现进度：✅ = P0 已实现；🔒 = 契约已冻结、P1/P2 交付时实现（字段与状态码不再变更）。

## 1. 通用约定

| 项 | 约定 |
| --- | --- |
| Base URL | `/api`（同源部署；开发环境 Vite 代理到 `http://127.0.0.1:8000`） |
| 认证 | 登录后下发 `HttpOnly` 会话 Cookie（`dataagent_session`，`SameSite=Lax`，默认 7 天） |
| 内容类型 | 请求/响应均为 `application/json`，上传为 `multipart/form-data` |
| 时间格式 | ISO-8601 UTC，例如 `2026-12-09T06:00:00Z` |
| 请求追踪 | 服务端返回 `X-Request-ID`；错误信封中也携带 `request_id` |
| 上传限制 | 单文件 ≤ 50MB；仅 `.xlsx` / `.csv`；xlsx 需为 Excel 2007+（zip）格式 |

### 1.1 错误信封

所有非 2xx 响应统一为：

```json
{
  "error": {
    "code": "FILE_PARSE_FAILED",
    "message": "列「收入」有 3/10 个值无法解析为 int，超过容忍阈值，请修正文件后重试",
    "details": { "column": "收入", "failed": 3, "attempted": 10, "examples": ["不是数字4"] },
    "request_id": "b1f0c2d3e4..."
  }
}
```

### 1.2 错误码

| code | HTTP | 说明 |
| --- | --- | --- |
| `BAD_REQUEST` | 400 | 请求不合法（如空文件） |
| `UNAUTHORIZED` | 401 | 未登录或会话过期 |
| `INVALID_CREDENTIALS` | 401 | 邮箱或密码不正确 |
| `FORBIDDEN` | 403 | 保留（P2 分享写权限） |
| `NOT_FOUND` | 404 | 路由不存在 |
| `DATASET_NOT_FOUND` | 404 | 数据集不存在或无权访问（避免泄露存在性） |
| `CONFLICT` | 409 | 资源冲突（如邮箱已注册） |
| `FILE_TOO_LARGE` | 413 | 超过 50MB 上限 |
| `UNSUPPORTED_FILE_TYPE` | 415 | 扩展名或文件魔数不合法 |
| `VALIDATION_ERROR` | 422 | 请求参数校验失败（`details.errors` 为字段错误列表） |
| `FILE_PARSE_FAILED` | 422 | 文件解析失败（含逐列转换失败说明，绝不静默错数） |
| `PROFILE_FAILED` | 422 | 列画像失败 |
| `INTERNAL_ERROR` | 500 | 服务器内部错误 |

### 1.3 枚举

- `semantic_type`: `temporal` / `categorical` / `numeric` / `metric` / `text` / `id`
- `dtype`: `int` / `float` / `string` / `datetime` / `bool`
- `metric_kind`: `summable` / `avg` / `ratio`
- `dataset.status`: `processing` / `ready` / `failed`

---

## 2. 认证

### 2.1 登录 ✅

`POST /api/auth/login`

```json
{ "email": "demo@example.com", "password": "********" }
```

`200 OK`，并下发会话 Cookie：

```json
{ "id": "6f1c…", "email": "demo@example.com", "display_name": "演示账号" }
```

错误：`401 INVALID_CREDENTIALS`。

### 2.2 当前用户 ✅

`GET /api/auth/me` → `200` 用户对象；未登录 `401 UNAUTHORIZED`。

### 2.3 登出 ✅

`POST /api/auth/logout` → `204 No Content`，服务端吊销会话并清除 Cookie。

---

## 3. 数据集

### 3.1 上传并生成画像 ✅

`POST /api/datasets`（`multipart/form-data`）

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `file` | file | 是 | `.xlsx` 或 `.csv`，≤ 50MB |
| `name` | string | 否 | 数据集展示名；缺省取文件名（≤200 字符） |

处理流程：上传校验（扩展名/大小/魔数）→ 解析（xlsx 多 Sheet / CSV 自动表头与类型）→ DuckDB 建表 → Parquet 快照 → 列画像 → 返回。

`201 Created`：

```json
{
  "dataset": {
    "id": "0f3c…",
    "owner_id": "6f1c…",
    "name": "华东销售数据",
    "original_filename": "华东销售.xlsx",
    "file_type": "xlsx",
    "size_bytes": 5242880,
    "version": 1,
    "status": "ready",
    "row_count": 120000,
    "table_count": 2,
    "created_at": "2026-12-09T06:00:00Z",
    "updated_at": "2026-12-09T06:00:03Z",
    "tables": [
      {
        "id": "a1b2…",
        "name": "销售明细",
        "position": 1,
        "row_count": 119000,
        "column_count": 8,
        "columns": [
          { "name": "月份", "dtype": "string", "temporal_format": "YYYY-MM" },
          { "name": "收入", "dtype": "float", "temporal_format": null }
        ]
      }
    ],
    "parse_report": { "…": "见 3.6" },
    "warnings": ["已跳过 1 个空行"]
  },
  "profile": { "…": "见 3.4" }
}
```

错误：`400 BAD_REQUEST`（空文件）、`413 FILE_TOO_LARGE`、`415 UNSUPPORTED_FILE_TYPE`、`422 FILE_PARSE_FAILED`。

### 3.2 数据集列表 ✅

`GET /api/datasets?limit=50&offset=0`

| 参数 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `limit` | int | 50 | 1–200 |
| `offset` | int | 0 | 分页偏移 |

`200 OK`：

```json
{ "items": [ { "…": "Dataset 对象" } ], "total": 1 }
```

仅返回当前登录用户拥有的数据集（文件级 ACL）。

### 3.3 数据集详情 ✅

`GET /api/datasets/{dataset_id}` → `200` Dataset 对象；无权访问统一 `404 DATASET_NOT_FOUND`。

### 3.4 列画像 ✅

`GET /api/datasets/{dataset_id}/profile`

```json
{
  "dataset_id": "0f3c…",
  "version": 1,
  "generated_at": "2026-12-09T06:00:03Z",
  "tables": [
    {
      "name": "销售明细",
      "row_count": 500000,
      "sample": {
        "strategy": "hybrid",
        "total_rows": 500000,
        "sampled_rows": 150000,
        "confidence": 0.3
      },
      "columns": [
        {
          "name": "月份",
          "position": 0,
          "dtype": "string",
          "semantic_type": "temporal",
          "null_count": 0,
          "null_rate": 0.0,
          "distinct_count": 24,
          "cardinality_ratio": 0.0002,
          "samples": ["2026-01", "2026-01", "2026-02"],
          "business_synonyms": ["时间", "日期", "date", "time", "month", "周期"],
          "sampled": true,
          "confidence": 0.3,
          "temporal": {
            "format": "YYYY-MM",
            "granularity": "month",
            "min": "2026-01",
            "max": "2027-12",
            "period_count": 24,
            "sampled": true,
            "estimated": false
          }
        },
        {
          "name": "收入",
          "position": 4,
          "dtype": "float",
          "semantic_type": "metric",
          "null_count": 0,
          "null_rate": 0.0,
          "distinct_count": 118500,
          "cardinality_ratio": 0.9958,
          "samples": ["12500.5", "8300.0"],
          "business_synonyms": ["营业额", "销售额", "营收", "revenue", "sales"],
          "sampled": true,
          "confidence": 0.3,
          "metric": { "metric_kind": "summable", "default_agg": "sum", "unit_guess": "amount" },
          "numeric": {
            "min": 100.0, "max": 50000.0, "mean": 25123.4, "std": 14200.1,
            "p25": 13000.0, "p50": 24800.0, "p75": 37000.0, "p95": 47200.0,
            "negative_rate": 0.0, "zero_count": 0, "outlier_count": 12
          }
        },
        {
          "name": "区域",
          "position": 1,
          "dtype": "string",
          "semantic_type": "categorical",
          "null_count": 0,
          "null_rate": 0.0,
          "distinct_count": 5,
          "cardinality_ratio": 0.00004,
          "samples": ["华东", "华南"],
          "business_synonyms": ["地区", "大区", "region"],
          "sampled": true,
          "confidence": 0.3,
          "categorical": {
            "values": [
              { "value": "华东", "count": 24800 },
              { "value": "华南", "count": 23700 }
            ],
            "truncated": false,
            "cardinality": 5
          }
        }
      ]
    }
  ]
}
```

字段说明：

| 字段 | 说明 |
| --- | --- |
| `sample.strategy` | `full`（≤10 万行全量）或 `hybrid`（前 10 万行 + 均匀抽样） |
| `sample.confidence` | 采样覆盖比例，全量为 1.0；画像所有列共享该置信度 |
| `temporal.format` | `datetime` / `YYYY-MM` / `YYYY-MM-DD` / `YYYYMMDD` / `excel_serial` / `YYYY` 等 |
| `temporal.granularity` | `day` / `week` / `month` / `year` |
| `temporal.period_count` | 按粒度去重后的周期数 |
| `categorical.truncated` | 枚举值是否被截断（≤50 全量，>50 取 top50 + 计数） |
| `metric.metric_kind` | `summable` / `avg` / `ratio`（归因仅对可加指标成立） |
| `metric.unit_guess` | `amount` / `count` / `percentage` / `unknown` |
| `business_synonyms` | 内置业务同义词（如「营业额 → 收入」），P1 支持用户补充 |

### 3.5 删除数据集 ✅

`DELETE /api/datasets/{dataset_id}` → `204 No Content`。仅 owner 可删；同时删除 DB 记录、原始文件与 Parquet 快照。

### 3.6 解析报告 `parse_report`

```json
{
  "generated_at": "2026-12-09T06:00:03Z",
  "duration_ms": 1870,
  "parser": "calamine",
  "file_type": "xlsx",
  "total_rows": 119000,
  "encoding": null,
  "tables": [
    {
      "name": "销售明细",
      "internal_name": "table_1",
      "row_count": 119000,
      "column_count": 8,
      "skipped_rows": 0,
      "empty_rows": 2,
      "extra_cells": 0,
      "hidden": false,
      "warnings": ["列「收入」有 2/119000 个值无法解析为 float，已置空（示例：N/A）"],
      "parser": "calamine"
    }
  ],
  "warnings": ["已跳过 1 个空行"]
}
```

> 解析器可插拔：`openpyxl`（流式）/ `calamine`（Rust，默认自动选择）；CSV 走 DuckDB `read_csv_auto`。
> 转换失败率 > 20% 时上传直接失败（`FILE_PARSE_FAILED`），低于阈值则逐列告警并将脏值置空。

---

## 4. 会话 / 问数（🔒 P1 冻结，未实现）

> 以下接口自 P0 冻结；P1 交付时按此实现。字段只增不改。

### 4.1 创建会话

`POST /api/sessions`

```json
{ "dataset_id": "0f3c…", "title": "华东销售分析" }
```

`201 Created`：`{ "id": "s1…", "dataset_id": "0f3c…", "dataset_version": 1, "created_at": "…" }`
会话创建时锁定数据集版本（回放基础）。

### 4.2 发送消息

`POST /api/sessions/{session_id}/messages`

```json
{ "text": "上个月各渠道收入占比" }
```

`202 Accepted`（预览开启时返回计划，等待确认）：

```json
{
  "message_id": "m1…",
  "plan": {
    "id": "p1…",
    "status": "pending_confirmation",
    "steps": [
      { "id": "step_1", "type": "filter", "summary": "筛选时间 = 上月" },
      { "id": "step_2", "type": "group_agg", "summary": "按渠道汇总收入" }
    ]
  }
}
```

### 4.3 确认 / 修改计划

`POST /api/sessions/{session_id}/plans/{plan_id}/confirm`

```json
{ "approved": true, "steps": null }
```

`202 Accepted`：执行转入 SSE 推送。

### 4.4 SSE 事件流

`GET /api/sessions/{session_id}/stream`（`text/event-stream`）

事件类型（冻结）：`message_delta` / `plan_ready` / `step_started` / `step_done` / `result` / `charts` / `trace_update` / `done` / `error`。

```
event: step_started
data: {"step_id":"step_1","summary":"筛选时间 = 上月"}

event: result
data: {"step_id":"step_2","columns":["渠道","收入"],"rows":[["电商",12345.0]],"truncated":false}
```

### 4.5 推导轨迹

`GET /api/sessions/{session_id}/trace` → 每个步骤的计划 JSON、编译 SQL、数据集版本、摘要、行数、耗时、状态。

### 4.6 导出

`POST /api/sessions/{session_id}/export`：`{ "format": "xlsx" | "png", "step_id": "step_2" }` → 文件流（`Content-Disposition: attachment`）。

### 4.7 分享

`POST /api/sessions/{session_id}/share` → `201 { "token": "sh_…", "url": "/share/sh_…" }`

### 4.8 只读回放

`GET /share/{token}`（非 `/api` 前缀）→ 只读回放视图（轨迹 + 已存结果，使用锁定快照重执行，结果确定可复现）。

---

## 5. 契约冻结与变更流程

- 本文件为 v1 基线，前端与 QA 以它为准。
- 新增字段：向后兼容，可随实现补充并在本文件登记。
- 修改/删除字段、改变状态码或语义：需在 issue 上说明原因与迁移方案，并更新本文件的版本记录。
- OpenAPI 实时文档：`GET /api/docs`（Swagger UI）、`GET /api/openapi.json`。

### 版本记录

| 日期 | 版本 | 说明 |
| --- | --- | --- |
| 2026-12-09 | v1.0 | P0 冻结：认证、数据集上传/列表/详情/画像/删除；会话与洞察接口面冻结待实现 |
