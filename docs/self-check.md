# P3 加固与验收自检报告

- 日期：2026-12-09
- 环境：macOS（darwin 27.2.0 / Apple Silicon）、Python 3.12.10、DuckDB 2.0.1
- 基线：P2 合并后的 `main`（PR #4，merge commit `fdf341d`）
- 自动化回归：`cd backend && pytest -q` → **269 passed**；`ruff check app tests` / `ruff format --check` 通过

## 1. 三条 MVP 验收标准（`tests/test_mvp_acceptance.py`）

| # | 验收标准（产品 spec 第 5 节） | 自检方式 | 结果 |
| --- | --- | --- | --- |
| 1 | 5 分钟内完成首次可信问答 | 上传销售样例 → 提问「上月各渠道收入占比」→ 预览 → 确认 → 执行，断言回答含「电商」、轨迹全成功、SSE 有图表事件且最终 `done.succeeded` | PASS（流程耗时秒级，远低于 5 分钟） |
| 2 | 典型异动归因分钟级出结论（含证据、图表、可回看） | 12 个月销售数据（最后一个月华东/电商收入 10000→6000）→「为什么收入下降了」→ 断言贡献度明细、维度重要性排序、下钻建议、瀑布图、attribute 证据表可回看、xlsx 可导出、分享回放 `verified=true` | PASS（端到端秒级） |
| 3 | 问数结果可抽查核对 | 「各区域收入」→ 从轨迹取 group_agg 结果，与源数据逐区域独立复算比对 | PASS（逐项一致，误差 < 1e-6） |

## 2. SLO 压测（`backend/scripts/bench_p3.py`，20 并发 / 50 万行）

命令：`python scripts/bench_p3.py --rows 500000 --concurrency 20`

| 指标 | 目标（架构 5.2） | 实测 | 结论 |
| --- | --- | --- | --- |
| 上传解析（50 万行 / 20.73MB） | P95 < 5s | 3 次：0.554 / 0.343 / 0.325s，P95 **0.554s** | PASS |
| 分析步骤（50 万行，20 并发） | P95 < 30s，无超时死锁 | 20 次全部 succeeded，P95 **0.285s**，墙钟 0.290s，失败 0 | PASS |
| 单步超时降级 | 超时即降级、进程不卡死 | 1s 注入超时：`status=timeout`，1.02s 返回明确降级错误 | PASS |

压测过程中发现并修复的并发缺陷：

- 20 并发写入时 SQLite「先读后写」锁升级触发 `database is locked`：改为进程内串行化写事务
  （`Session.before_flush` 获取写锁，事务真正结束后释放），读写并发保持不变；
- 单请求可能同时持有编排会话与审计/预览会话，连接池上限不足导致排队自锁：文件型 SQLite
  连接池放宽为 `pool_size=20 / max_overflow=40`（SQLite 连接开销极低）。

## 3. 审计补全（`tests/test_audit.py`）

- 覆盖全部用户写操作：`auth.login` / `auth.logout` / `dataset.upload` / `dataset.delete` /
  `session.create` / `session.update` / `session.message` / `plan.confirm` / `plan.cancel` /
  `session.template_run` / `session.export` / `session.share`。
- 审计摘要只含元信息（文件名、大小、行数、plan_id、intent、步骤数、格式等），**不落数据原文**；
  用例用哨兵单元格值断言审计序列化结果中不出现。
- append-only：`audit_logs` 增加 SQLite `BEFORE UPDATE/DELETE` 触发器（迁移 `0005_audit_guards`），
  ORM 层同时拦截误改/误删；原始 SQL 篡改同样被数据库拒绝。

## 4. 配额与成本复核（`tests/test_llm_resilience.py` / `tests/test_result_cache.py`）

- 令牌预算：`ContextBuilder.fit_input_budget` 在每次 LLM 调用前兜底，估算超预算时按
  「画像压缩 → 中间结果压缩 → 丢弃最老轮次 → 压缩当前问题」收敛；单测断言实际送模消息
  估算 token ≤ 预算。
- 用量计量：`usage.calls / retries / failed_calls / input_tokens_est / output_tokens_est`
  经 `GET /api/sessions/{id}/capabilities` 暴露（仅计数，不含提示词与数据原文）。
- 结果缓存：键 = `(dataset_id, dataset_version, plan_hash)`；同计划第二次执行全部步骤标记
  `cached=true` 且不重算；版本/计划变化即产生新键；TTL 生效。命中/未命中计数可在
  `capabilities.result_cache` 查看。
- LLM 加固：瞬时故障重试 1 次；连续失败达到阈值熔断并切引导式模板；冷却期结束后由后台
  探测线程每 30s 主动探测一次，成功即自动恢复对话模式（`llm_state=half_open → closed`）。

## 5. 归因边界固定夹具（`tests/fixtures/attribution_cases.json` + `tests/test_attribution_fixtures.py`）

| 用例 | 关键断言 |
| --- | --- |
| 可加性恒等式 / 维度重要性 | 同维度 ΣΔᵢ = 维度总变化；Σ贡献度 = 总变化/Σ\|Δᵢ\|；集中度高的维度排第一 |
| 负值与上期零基数 | 零基数成员贡献度按绝对贡献计算，结论明确提示「上期基数为 0」 |
| 不完整周期 | 各维度总变化不一致时给出显式提示，不强行下结论 |
| 均值/比率指标 | `metric_kind=ratio/avg` 时提示不满足可加性、建议改用可加口径 |
| < 2 周期 | 降级为截面分布分析，结论明示「该文件缺少历史周期」 |
| ≥ 8 周期 | 输出幅度 + z-score/MAD 显著性双结论 |
| 零基数变化率 | 变化率不可定义时显式说明 |

## 6. 残余风险与边界

- SQLite 单写者：写事务在进程内串行化；并发上升或跨进程部署应切 Postgres（一条配置切换）。
- LLM 用量为字符估算 token（MVP 不引入 tokenizer），偏保守；真实计费以供应商账单为准。
- 压测文件为 CSV（DuckDB 原生读取最快路径）；P0 已记录 50 万行 xlsx 解析在 5s SLO 边界。
  LIBI-15 起默认解析器改为 fastexcel（Arrow 列式），高密度 ~50MB xlsx 解析降至 5s 内
  （见 README 基准与 PR 证据）。
- 审计表 append-only 触发器目前为 SQLite 实现；切换 Postgres 时需同步迁移触发器。
