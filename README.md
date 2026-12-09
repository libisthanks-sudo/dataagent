# dataagent

对话式 Excel 分析助手（MVP）—— 上传 Excel/CSV，自动完成解析与列级语义画像，为后续「问数 / 异动归因」打好可信底座。

- 产品 Spec / 架构设计：见 Multica 工作区文档（本仓库只承载可执行代码与 REST 契约）
- 形态：模块化单体（FastAPI + React SPA + DuckDB + SQLite）
- REST 契约：`docs/api.md`（v1 冻结）

## 仓库结构

```
.
├── backend/
│   ├── app/
│   │   ├── main.py            # FastAPI 入口与装配
│   │   ├── config.py          # pydantic-settings 配置
│   │   ├── api/               # 路由、依赖注入、响应序列化
│   │   ├── domain/
│   │   │   ├── interfaces.py  # 模块间接口锚点（唯一依赖锚点）
│   │   │   ├── ingestion/     # 可插拔解析器、表头识别、类型推断、DuckDB 装载
│   │   │   ├── semantics/     # 列画像、时间格式、业务同义词、NL→列解析
│   │   │   ├── platform/      # 认证、ACL（单一强制点）、审计、缓存
│   │   │   └── orchestrator/ execution/ insight/ trust/ presentation/  # P1/P2 预留
│   │   ├── llm/               # LLM Provider 抽象（P1）
│   │   ├── models/            # SQLAlchemy ORM
│   │   ├── storage/           # StorageService 本地实现
│   │   └── jobs/              # 异步任务状态机（P1）
│   ├── migrations/            # Alembic 迁移
│   ├── scripts/bench_upload.py
│   └── tests/                 # 按领域组织的单测
├── frontend/                  # React 18 + Vite + TypeScript
├── docs/api.md                # REST 契约 v1（冻结）
├── Dockerfile                 # 单容器部署（前端构建产物由后端托管）
└── .github/workflows/ci.yml   # lint + 单测 + 前端构建
```

**依赖方向**：`api → orchestrator → {semantics, execution, insight, trust, presentation, platform}`；`ingestion → semantics`（解析后触发画像）。各领域模块不得互相 import 实现，只依赖 `app/domain/interfaces.py`（由 `tests/test_module_boundaries.py` 强制校验）。

## 快速开始

### 1. 后端（Python 3.12）

```bash
cd backend
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -e ".[dev]"
source .venv/bin/activate

# 可选：写入 .env 配置（见下文环境变量）
cp .env.example .env

# 创建本地账号（交互输入密码）
python -m app.cli create-user --email demo@example.com --display-name 演示账号

# 启动（自动建表；开发环境）
uvicorn app.main:app --reload --port 8000
```

- API 文档：<http://127.0.0.1:8000/api/docs>
- 健康检查：`GET /healthz`

### 2. 前端

```bash
cd frontend
npm install
npm run dev       # http://127.0.0.1:5173，/api 代理到 8000
```

### 3. 单容器运行

```bash
docker build -t dataagent .
docker run -p 8000:8000 -v dataagent-data:/data \
  -e DATAAGENT_BOOTSTRAP_EMAIL=demo@example.com \
  -e DATAAGENT_BOOTSTRAP_PASSWORD='change-me-please' \
  dataagent
```

容器启动时自动执行 `alembic upgrade head`；`/data` 挂载元数据库、原始文件与 Parquet 快照。

## 环境变量

前缀 `DATAAGENT_`，支持 `.env`（见 `backend/.env.example`）：

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `DATABASE_URL` | `sqlite:///./var/dataagent.db` | 元数据库；换 Postgres 仅改连接串 + 迁移 |
| `STORAGE_DIR` | `./var/storage` | 原始文件与 Parquet 快照目录 |
| `MAX_UPLOAD_BYTES` | `52428800` | 上传大小上限（50MB） |
| `XLSX_PARSER` | `auto` | `auto` / `openpyxl` / `calamine`（auto 优先 calamine） |
| `PROFILE_FULL_LIMIT` | `100000` | ≤ 该行数全量画像 |
| `PROFILE_HYBRID_SAMPLE` | `50000` | > 该阈值时额外均匀抽样行数 |
| `INFER_SAMPLE_ROWS` | `10000` | 类型推断采样行数 |
| `MAX_COERCION_FAILURE_RATIO` | `0.2` | 单列转换失败率上限，超过则解析失败 |
| `SESSION_TTL_SECONDS` | `604800` | 登录会话有效期（7 天） |
| `COOKIE_SECURE` | `false` | HTTPS 部署时置为 `true` |
| `BOOTSTRAP_EMAIL` / `BOOTSTRAP_PASSWORD` | 空 | 启动时引导创建账号 |
| `FRONTEND_DIST` | `./static` | 前端构建产物目录（存在时由后端托管 SPA） |
| `CORS_ORIGINS` | `["http://localhost:5173"]` | 前后端分离开发时的允许来源 |
| `LLM_BASE_URL` | `https://api.openai.com/v1` | OpenAI 兼容网关地址（内部网关可覆盖） |
| `LLM_API_KEY` | 空 | 未配置时自动走规则模板降级（全链路可出结果） |
| `LLM_MODEL` | `gpt-4o-mini` | 计划生成与结论合成使用的模型 |
| `STEP_TIMEOUT_SECONDS` | `30` | 单分析步骤超时；超时中止该步并返回部分结论 |
| `RESULT_MAX_ROWS` / `RESULT_MAX_COLUMNS` | `50` / `10` | 结果规整上限（进入响应与上下文） |
| `CACHE_TTL_SECONDS` | `3600` | 执行结果缓存 `(dataset_id, version, plan_hash)` 的 TTL |

## P0 交付范围

- **工程骨架**：monorepo、`domain/interfaces.py` 接口锚点、模块单向依赖校验、CI（ruff + pytest + 前端构建）、Docker 单容器。
- **REST 契约冻结**：`docs/api.md`（认证 / 数据集 / 画像；会话与洞察接口面已冻结待 P1/P2 实现）。
- **Ingestion**：openpyxl(read_only) / calamine 可插拔 xlsx 解析（多 Sheet、标题行与表头识别、类型推断）、DuckDB CSV 引擎（UTF-8/UTF-8 BOM/GB18030）、DuckDB 建表 + Parquet 快照、本地上传校验与明确报错。
- **Semantics 列画像**：`semantic_type` / `dtype` / 时间格式与粒度 / 枚举值 / 数值统计 / `metric_kind` / 业务同义词；≤10 万行全量，更大按「前 10 万行 + 均匀抽样」并标注置信度。
- **Platform 基础**：bcrypt + 会话 Cookie 登录（`AuthProvider` 预留 SSO/OIDC）、`check_access` 文件级 ACL 单一强制点、append-only 审计、进程内缓存。
- **前端**：登录页、数据集管理页、拖拽上传、画像「已就绪」卡片（语义标签 / 枚举 / 指标口径 / 同义词 / 采样置信度）。

## P1 交付范围（问数闭环 S1）

- **计划 DSL + 确定性编译器**（`domain/execution`）：白名单步骤（filter / group_agg / compare_period / anomaly_detect / attribute / drilldown / sort / top_n / limit / export）；`validate(plan, profile)` 对照列画像拦截幻觉列名、非法枚举、类型与时间粒度不匹配；`compile(plan, profile)` 输出确定性 DuckDB SQL。**LLM 只生成计划 JSON，绝不直接生成 SQL**；校验失败会把错误反馈给 LLM 做一次修订重试，再失败则降级规则模板。
- **执行器**：DuckDB 按请求开合（内存库 + Parquet 快照视图）；单步骤超时 30s 通过 `interrupt()` 中止并返回部分结论；结果规整 ≤50 行 × ≤10 列、数值保留有效位。
- **编排**：会话锁定数据集版本、多轮 filter 栈、意图识别、LLM Provider 抽象（OpenAI 兼容 + JSON schema 结构化输出 + 流式）、ContextBuilder 令牌预算（输入 ≤16K / 输出 ≤4K，画像压缩 > 结果压缩 > 丢弃最老轮次，原始数据行永不进入上下文）。
- **SSE 与异步**：`message_delta / plan_ready / step_started / step_done / result / charts / trace_update / done / error`；进程内 asyncio 任务池 + `jobs` 状态机落库（重启后 running→failed）；`Last-Event-ID` 断点续传；首字节立即返回。
- **Trust**：步骤预览确认（会话级开关默认开；洞察类计划强制预览）、推导轨迹持久化（计划 JSON + 编译 SQL + 数据集版本 + 摘要 + 耗时，两层可审计）。
- **结果缓存**：`(dataset_id, dataset_version, plan_hash)` 键缓存，同计划不重算。
- **前端**：对话页（消息流 + SSE 增量回答）、计划预览确认面板（可展开 SQL）、ECharts 图表、推导轨迹时间线、结果表。

## 测试与质量

```bash
cd backend
ruff check app tests && ruff format --check app tests
pytest               # 解析器 / 画像器 / 认证 / ACL / API / 模块边界
```

```bash
cd frontend
npm run build        # tsc --noEmit + vite build
```

### 性能基准

```bash
cd backend
python scripts/bench_upload.py --rows 100000 --format xlsx
python scripts/bench_upload.py --rows 500000 --format xlsx   # 约 35.5MB / 5.5M 单元格
python scripts/bench_upload.py --file /path/to/real.xlsx --json
```

基准覆盖「解析 + 建表 + Parquet 快照 + 列画像」全链路。开发机（macOS arm64，构建期负载较高）实测：

| 文件 | 行 × 列 | 大小 | 解析 + 画像 | 解析器 |
| --- | --- | --- | --- | --- |
| CSV | 300,000 × 11 | 30.9MB | **0.51s** | DuckDB CSV |
| xlsx | 100,000 × 11 | 7.1MB | **1.24s** | calamine |
| xlsx（产品上限行数） | 500,000 × 11 | 35.5MB | **4.96–5.03s** | calamine |

50MB SLO 的瓶颈在 xlsx 单元格解析（openpyxl 慢一个数量级，默认已用 calamine）。500k 行合成基准含 550 万单元格与高基数文本，落在 5s 边界；CSV 与常规密度 xlsx 明显低于目标。解析器接口可插拔（openpyxl / calamine），后续可在不改上层的前提下替换更快的实现。

## 数据与安全

- 数据集默认仅 owner 可见；所有读取/写入路径都经过 `Platform.check_access` 单一强制点（P2 的只读分享将扩展同一函数）。
- 上传文件以随机 ID 落盘，原始文件名只作展示；路径穿越防护在 `LocalStorage`。
- 审计日志只记录操作元数据，不落数据原文；LLM 上下文（P1）只进列画像与聚合结果。
- 生产部署请设置 `COOKIE_SECURE=true`、强密码，并使用反向代理 TLS。
