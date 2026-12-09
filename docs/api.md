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
| `SESSION_NOT_FOUND` | 404 | 会话/计划不存在或无权访问（避免泄露存在性） |
| `DATASET_NOT_READY` | 409 | 数据集仍在处理或失败，不能开始分析 |
| `PLAN_INVALID` | 422 | 分析计划未通过校验（`details.errors` 为可纠正的逐条错误：幻觉列名 / 非法枚举 / 类型不匹配 / 周期不足） |
| `PLAN_FAILED` | 422 | 计划生成失败（LLM 与规则模板均不可用） |
| `INSUFFICIENT_PERIODS` | 422 | 时间列周期数 < 2，无法做时间异动；计划校验错误码之一，建议改用截面分布分析 |
| `EXPORT_EMPTY` | 409 | 会话尚无可导出的分析结果 |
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
  "parser": "fastexcel",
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
      "parser": "fastexcel"
    }
  ],
  "warnings": ["已跳过 1 个空行"]
}
```

> 解析器可插拔：`fastexcel`（calamine Rust 内核 + Arrow 列式，默认自动选择）/ `calamine`（行流）/ `openpyxl`（流式）；CSV 走 DuckDB `read_csv_auto`。
> 转换失败率 > 20% 时上传直接失败（`FILE_PARSE_FAILED`），低于阈值则逐列告警并将脏值置空。

---

## 4. 会话 / 问数 ✅（P1 已实现）

> 以下接口自 P0 冻结；P1 按此实现，字段只增不改。

### 4.1 创建会话 ✅

`POST /api/sessions`

```json
{ "dataset_id": "0f3c…", "title": "华东销售分析" }
```

`201 Created`：

```json
{
  "id": "s1…", "dataset_id": "0f3c…", "dataset_version": 1,
  "title": "华东销售分析", "preview_enabled": true,
  "created_at": "…", "updated_at": "…"
}
```

会话创建时锁定数据集版本（回放与结果缓存基础）；`preview_enabled` 为会话级预览开关，默认开启。

### 4.2 会话详情 / 更新设置 ✅

`GET /api/sessions/{session_id}` → 会话对象 + `messages`（`id/role/content/plan_id/created_at`）。
`PATCH /api/sessions/{session_id}`：`{ "preview_enabled": false }` → 更新后的会话对象。

### 4.3 发送消息 ✅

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
    "table": "销售明细",
    "intent": "query",
    "degraded": false,
    "notes": [],
    "steps": [
      {
        "id": "step_1", "type": "filter",
        "summary": "筛选「月份」= 2026-04",
        "sql": "WITH step_1 AS (…) SELECT * FROM step_1"
      },
      { "id": "step_2", "type": "group_agg", "summary": "按「渠道」分组汇总 求和(收入)", "sql": "…" },
      { "id": "step_3", "type": "sort", "summary": "按「收入_sum」降序排序", "sql": "…" }
    ]
  },
  "job_id": null,
  "degraded": false,
  "notes": []
}
```

预览关闭（`preview_enabled=false`）时直接执行：`plan` 为 `null`，返回 `job_id`，执行事件经 SSE 推送。

响应中的 `stream_from` 是本次执行事件的 SSE 起点（事件序号）：客户端接入
`GET /api/sessions/{id}/stream?last_event_id=<stream_from>`，即可跳过历史事件。
不传游标时服务端从 0 重放整段会话，多轮对话会先遇到上一轮的 `done` 而立即关闭连接。

洞察类计划（intent 为 `anomaly` / `attribution`）始终强制预览一次。

### 4.4 确认 / 修改计划 ✅

`POST /api/sessions/{session_id}/plans/{plan_id}/confirm`

```json
{ "approved": true, "steps": null }
```

- `approved=false` → `202 { "status": "cancelled", "plan_id": "…" }`，不执行任何步骤；
- `steps` 非空 → 用修改后的步骤替换计划（重新校验，失败返回 `422 PLAN_INVALID`）；
- 确认成功 → `202 { "status": "executing", "plan_id": "…", "job_id": "…", "stream_from": 21 }`，执行转入 SSE 推送；`stream_from` 语义同 4.3。

### 4.5 SSE 事件流 ✅

`GET /api/sessions/{session_id}/stream`（`text/event-stream`）

事件类型（冻结）：`message_delta` / `plan_ready` / `step_started` / `step_done` / `result` / `charts` / `trace_update` / `done` / `error`。

- 帧格式：`id: <seq>` + `event: <type>` + `data: <JSON>`；支持 `Last-Event-ID` 请求头从断点续传；
- 连接后先回放该会话已产生的事件，再持续推送；空闲每 20s 发送 `: keepalive`；
- `result` 事件只对聚合/取数类步骤发送（filter/sort 等仅报行数，不推送原始数据行）：

```
event: step_started
data: {"step_id":"step_1","summary":"筛选「月份」= 2026-04"}

event: result
data: {"step_id":"step_2","step_type":"group_agg","columns":["渠道","收入_sum"],"rows":[["电商",10100.0]],"total_rows":2,"truncated":false}

event: charts
data: {"step_id":"step_4","chart":{"type":"waterfall","option":{…ECharts option…}},"insights":{…}}

event: done
data: {"plan_id":"p1…","job_id":"j1…","status":"succeeded","notes":[],"insights":{…},"suggestions":["按渠道拆解收入的变化"]}
```

`done.status`：`succeeded` / `partial`（部分步骤降级）/ `failed` / `timeout` / `cancelled`。
单步骤超时（默认 30s）会中止该步，推送已完成步骤的结果 + `error` 与 `done`（`partial`），绝不无限制等待。

P2 增补字段（只增不改，旧客户端可忽略）：

- `result.step_type`：步骤类型；`attribute` 时前端将表格呈现为「证据表」。
- `charts.chart.type` 新增 `waterfall`（贡献瀑布图，正/负贡献 + 合计）。
- `done.insights`：结构化洞察结论
  `{"anomaly": {…}, "attribution": {…dimension_ranking / contributors / notes…}, "suggestions": [...]}`；
  `done.suggestions`：建议的下钻问题文本列表（可直接作为下一条用户消息发送）。

### 4.6 推导轨迹 ✅

`GET /api/sessions/{session_id}/trace`

```json
{
  "session_id": "s1…",
  "dataset_version": 1,
  "items": [
    {
      "step_id": "step_1",
      "sequence": 0,
      "step_type": "filter",
      "summary": "筛选「月份」= 2026-04",
      "plan_step": { "id": "step_1", "type": "filter", "condition": { "…": "…" } },
      "sql": "WITH step_1 AS (…) SELECT * FROM step_1",
      "dataset_version": 1,
      "output_summary": { "columns": ["…"], "rows": [], "truncated": false },
      "row_count": 2,
      "duration_ms": 3,
      "status": "succeeded",
      "error": null,
      "cached": false,
      "created_at": "…"
    }
  ]
}
```

轨迹持久化计划 JSON + 编译 SQL + 数据集版本 + 摘要 + 耗时；聚合类步骤保留结果摘要（≤50 行 × ≤10 列），filter/sort 等只保留行数。

### 4.7 导出 ✅（P2 实现）

`POST /api/sessions/{session_id}/export`：`{ "format": "xlsx" | "png", "step_id": "step_2" }` → 文件流（`Content-Disposition: attachment`）。

- `xlsx`：会话内全部可导出分析步骤各一个 Sheet（说明页 + 证据表）；`step_id` 指定时只导出该步；
- `png`：服务端按 ECharts option 渲染图表（归因结果为贡献瀑布图）；
- 无结果时 `409 EXPORT_EMPTY`。实现记录到审计（`session.export`）。

### 4.8 分享 ✅（P2 实现）

`POST /api/sessions/{session_id}/share` → `201 { "token": "sh_…", "url": "/share/sh_…", "created_at": "…", "dataset_version": 1 }`

库中只存 token 的 SHA-256 摘要；分享视图固定会话创建时锁定的 `dataset_version`。

### 4.9 只读回放 ✅（P2 实现）

`GET /share/{token}`（非 `/api` 前缀）→ 只读回放视图。有前端构建产物时返回 SPA（前端渲染）；
否则直接返回与 `GET /api/share/{token}` 相同的数据面：

```json
{
  "token": "sh_…",
  "dataset": { "name": "…", "version": 1, "row_count": 120000 },
  "session": { "title": "华东销售分析", "created_at": "…" },
  "messages": [{ "role": "user", "content": "…" }],
  "plans": [{ "id": "p1…", "intent": "attribution", "steps": [{ "id": "s1", "type": "anomaly_detect", "summary": "…" }] }],
  "trace": [{ "step_id": "s1", "sql": "…", "output_summary": { "rows": [] }, "status": "succeeded" }],
  "charts": [{ "step_id": "s4", "chart": { "type": "waterfall", "option": {} } }],
  "replay": {
    "available": true,
    "verified": true,
    "plan_id": "p1…",
    "results": [{ "step_id": "s4", "step_type": "attribute", "columns": ["…"], "rows": [], "status": "succeeded" }],
    "charts": []
  }
}
```

回放使用已存计划对锁定的 Parquet 快照重执行；`verified=true` 表示全部步骤成功、结果确定可复现。
分享内容只展示计划、聚合结果与轨迹摘要，不包含 filter/取数步骤的原始数据行。

### 4.10 能力探测与引导式模板 ✅（P2 新增，向后兼容）

`GET /api/sessions/{session_id}/capabilities`

```json
{ "llm_configured": true, "llm_available": false, "mode": "guided",
  "retry_after_seconds": 42, "last_error": "upstream timeout",
  "llm_state": "open",
  "usage": { "calls": 12, "retries": 1, "failed_calls": 2,
             "input_tokens_est": 3200, "output_tokens_est": 640 },
  "result_cache": { "hits": 3, "misses": 5 } }
```

`llm_state` 为 `closed / open / half_open`；`usage` 是进程内估算 token 用量（不含提示词原文，
仅计数）；`result_cache` 是结果缓存命中统计。三者均为 P3 向后兼容新增。

`GET /api/sessions/{session_id}/templates` → 上述字段 + `templates`：

```json
{ "mode": "guided", "llm_available": false,
  "templates": [
    { "id": "overview_total", "kind": "query", "title": "收入总览", "question": "收入总计是多少", "description": "…" },
    { "id": "by_dimension", "kind": "query", "title": "按区域看收入", "question": "各区域的收入", "description": "…" },
    { "id": "period_compare", "kind": "compare", "title": "最近两期环比", "question": "收入最近两期环比", "description": "…" },
    { "id": "anomaly_attribution", "kind": "attribution", "title": "异动归因向导", "question": "最近一期收入为什么变化", "description": "…" }
  ] }
```

`POST /api/sessions/{session_id}/templates/{template_id}` → `202`，响应同 4.3（额外含 `template_id`）。
模板直接映射为分析计划，**全链路不经过 LLM**，走确定性编译与执行；洞察类模板仍强制预览一次。
LLM 恢复后 `capabilities.llm_available` 变为 `true`，前端自动切回对话模式。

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
| 2026-12-09 | v1.1 | P1 实现会话/消息/确认/SSE/轨迹；新增会话详情与 `PATCH /api/sessions/{id}`（向后兼容新增）；新增错误码 `SESSION_NOT_FOUND` / `DATASET_NOT_READY` / `PLAN_INVALID` / `PLAN_FAILED`；计划步骤新增 `sql` 字段（只增不改） |
| 2026-12-09 | v1.2 | QA（LIBI-10）：消息/确认响应新增 `stream_from`（SSE 起点，修复多轮对话重放旧 `done` 导致事件流提前关闭）；P2 实现导出/分享/回放；SSE `result` 新增 `step_type`，`charts.type` 新增 `waterfall`，`done` 新增 `insights` / `suggestions`；新增 `GET /api/sessions/{id}/capabilities`、`GET/POST /api/sessions/{id}/templates…`、`GET /api/share/{token}`（向后兼容新增）；新增错误码 `INSUFFICIENT_PERIODS` / `EXPORT_EMPTY` |
| 2026-12-09 | v1.3 | P3 加固：`capabilities` 新增 `llm_state` / `usage` / `result_cache`（向后兼容新增）；审计表改为数据库级 append-only（无 API 变更）；LLM 瞬时故障重试 1 次、熔断后定时探测恢复 |
