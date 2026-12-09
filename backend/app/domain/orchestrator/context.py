# ruff: noqa: E501  （本文件的提示词模板按行展示 DSL，长行是有意为之）
"""ContextBuilder：令牌预算内组装 LLM 上下文（架构文档 2.6）。

铁律：**原始数据行永不进入 LLM 上下文**。这里只放：
1. 列画像元数据（压缩后 ≤ 3K tokens）；
2. 聚合中间结果（≤ 50 行 × ≤ 10 列，再按预算截断）；
3. 计划 JSON / 多轮对话文本。

预算执行顺序：画像压缩 > 中间结果压缩 > 丢弃最老轮次。
"""

from __future__ import annotations

import json
from typing import Any

from app.config import Settings
from app.domain.execution.profile import DatasetProfile
from app.llm.base import estimate_tokens, truncate_to_tokens

PLAN_SYSTEM_PROMPT = """你是 dataagent 的分析计划生成器。用户最多能看到列画像与聚合结果，原始数据行永不进入上下文。

只能输出一个 JSON 对象（不要 Markdown 代码围栏，不要解释），结构：
{
  "table": "表名（多表时必填，单表可省略）",
  "intent": "query | compare | anomaly | attribution | drilldown | export",
  "rationale": "一句话说明分析口径",
  "steps": [ ... ]
}

步骤白名单（type 与参数，参数名必须完全一致）：
1. filter: {"id":"step_1","type":"filter","condition":{"column":"列名","op":"in|eq|gt|lt|between","value":...}}
2. group_agg: {"id":"step_2","type":"group_agg","dimensions":["维度列"],"metrics":[{"column":"指标列","function":"sum|avg|count|max|min|distinct","alias":null}]}
3. compare_period: {"id":"step_3","type":"compare_period","metric":"指标列","time_column":"时间列","granularity":"day|week|month|quarter|year","aggregation":"sum","current":null,"previous":null}
4. anomaly_detect: {"id":"step_3","type":"anomaly_detect","metric":"指标列","time_column":"时间列","granularity":"month","threshold":null,"method":"ratio|zscore|mad"}（threshold 可省略：ratio 默认 5%，zscore 默认 2σ，mad 默认 3.5）
5. attribute: {"id":"step_4","type":"attribute","metric":"指标列","time_column":"时间列","granularity":"month","dimensions":["维度列"],"top_k":5}
6. drilldown: {"id":"step_3","type":"drilldown","dimensions":["维度列"],"metric":"指标列","aggregation":"sum","filters":[],"top_k":10}
7. sort: {"id":"step_5","type":"sort","column":"结果列名","direction":"desc"}
8. top_n: {"id":"step_5","type":"top_n","column":"结果列名","n":10,"direction":"desc"}
9. limit: {"id":"step_5","type":"limit","n":50}
10. export: {"id":"step_6","type":"export","columns":["列名"],"filters":[]}

硬性规则：
- 列名必须来自下方列画像，禁止编造；类别列的筛选值必须是画像中的合法枚举。
- 指标聚合：sum/avg 只能用于数值指标；比率类指标（metric_kind=ratio）不得求和，用 avg。
- 「上月/本月」等相对时间：用时间列画像的 max 周期作为筛选值（等值 filter）。
- 汇总结果排序：group_agg 之后的 sort/top_n 必须引用 group_agg 的输出列名（指标别名默认是「指标列_函数」，如 收入_sum）。
- 问数（S1）通常是 filter → group_agg → sort；不要生成多余的步骤。
- 指标类型 summable 才能做贡献度分解（attribute）。
- 异动归因（S3）：先 anomaly_detect 再 attribute，两者都基于明细数据（不要接在 group_agg 之后）；
  时间列 period_count < 2 时不要生成异动/归因步骤，改用 group_agg 做截面分布分析并在 rationale 说明。
- 多轮下钻：下方「已应用的筛选」是会话 filter 栈；追问（如「其中…」「…里什么产品掉的」）必须
  先用 filter 步骤显式继承这些条件，再生成 attribute（问「为什么/掉了」）或 drilldown（问「分布/明细」）。
- 相关性维度选择：优先选择类别列（categorical）做 attribute 的 dimensions，最多 3 个。
"""

ANSWER_SYSTEM_PROMPT = """你是数据分析师。只根据用户问题、分析计划与给出的聚合结果回答，不得编造数据。
用中文简洁作答：先给结论（关键数字与单位），再补充 1-2 句口径说明；如果结果被截断或步骤降级，明确说明。
不要输出 Markdown 表格，不要提及"根据上下文"之类的过程话术。"""


class ContextBuilder:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    # ------------------------------------------------------------------
    # 计划生成上下文
    # ------------------------------------------------------------------
    def plan_messages(
        self,
        *,
        dataset: DatasetProfile,
        question: str,
        filters: list[dict[str, Any]] | None = None,
        history: list[dict[str, str]] | None = None,
        repair_note: str | None = None,
        metric_context: str | None = None,
    ) -> list[dict[str, str]]:
        system = PLAN_SYSTEM_PROMPT
        system_tokens = estimate_tokens(system)
        remaining = max(512, self.settings.llm_input_token_budget - system_tokens - 400)
        profile_budget = min(self.settings.llm_profile_token_budget, remaining // 2)
        digest = self.profile_digest(dataset, max_tokens=profile_budget)

        filters_text = _format_filters(filters or [])
        question_tokens = estimate_tokens(question)
        final_budget = max(
            256,
            self.settings.llm_input_token_budget
            - system_tokens
            - estimate_tokens(digest)
            - question_tokens
            - 200,
        )
        # 问题放在最前面：即使触发预算截断，也绝不丢用户问题
        final_text = (
            f"## 用户问题\n{question}\n\n## 列画像\n{digest}"
            + (
                f"\n\n## 当前分析指标（多轮上下文）\n{metric_context}"
                "（未点名指标时沿用；归因/异动不要继承时间筛选，否则只剩 1 个周期）"
                if metric_context
                else ""
            )
            + (f"\n\n## 已应用的筛选（多轮上下文）\n{filters_text}" if filters_text else "")
            + (f"\n\n## 输入修正提示\n{repair_note}" if repair_note else "")
        )
        if estimate_tokens(final_text) > final_budget:
            final_text = truncate_to_tokens(final_text, final_budget)

        messages: list[dict[str, str]] = [{"role": "system", "content": system}]
        for turn in self._history_messages(history or []):
            messages.append(turn)
        messages.append({"role": "user", "content": final_text})
        return self._fit_budget(messages)

    def profile_digest(self, dataset: DatasetProfile, *, max_tokens: int | None = None) -> str:
        budget = max_tokens or self.settings.llm_profile_token_budget
        lines: list[str] = []
        for table in dataset.tables:
            lines.append(f"数据表「{table.name}」：")
            for column in table.columns:
                lines.append("- " + _column_digest(column))
        text = "\n".join(lines)
        if estimate_tokens(text) <= budget:
            return text
        # 逐级压缩：先砍枚举值，再砍同义词，最后截断
        compact: list[str] = []
        for table in dataset.tables:
            compact.append(f"数据表「{table.name}」：")
            for column in table.columns:
                compact.append("- " + _column_digest(column, include_enums=False))
        text = "\n".join(compact)
        return truncate_to_tokens(text, budget)

    # ------------------------------------------------------------------
    # 结果合成上下文
    # ------------------------------------------------------------------
    def answer_messages(
        self,
        *,
        question: str,
        plan_summary: str,
        results: list[dict[str, Any]],
        notes: list[str] | None = None,
    ) -> list[dict[str, str]]:
        system = ANSWER_SYSTEM_PROMPT
        payload = {
            "question": question,
            "plan": plan_summary,
            "results": results,
            "notes": notes or [],
        }
        body = json.dumps(payload, ensure_ascii=False, default=str)
        result_budget = min(
            self.settings.llm_result_token_budget,
            max(512, self.settings.llm_input_token_budget - estimate_tokens(system) - 400),
        )
        body = truncate_to_tokens(body, result_budget)
        return [
            {"role": "system", "content": system},
            {
                "role": "user",
                "content": "以下是问数计划与聚合结果（行/列已截断），请给出结论：\n" + body,
            },
        ]

    # ------------------------------------------------------------------
    # 预算工具
    # ------------------------------------------------------------------
    def _history_messages(self, history: list[dict[str, str]]) -> list[dict[str, str]]:
        turns = history[-self.settings.llm_history_turns * 2 :]
        messages: list[dict[str, str]] = []
        for item in turns:
            role = str(item.get("role") or "user")
            if role not in {"user", "assistant"}:
                continue
            content = str(item.get("content") or "")
            messages.append({"role": role, "content": truncate_to_tokens(content, 600)})
        return messages

    def fit_input_budget(
        self, messages: list[dict[str, str]], budget: int | None = None
    ) -> list[dict[str, str]]:
        """公开的硬预算入口：调用 LLM 前再兜底一次，保证输入 token 不超预算。"""
        return self._fit_budget(messages, budget)

    def estimated_tokens(self, messages: list[dict[str, str]]) -> int:
        """估算一组消息的输入 token（用于成本计量与预算断言）。"""
        return sum(estimate_tokens(message.get("content") or "") for message in messages)

    def _fit_budget(
        self, messages: list[dict[str, str]], budget: int | None = None
    ) -> list[dict[str, str]]:
        """超出输入预算时从最老的历史轮次开始丢弃，系统提示与当前问题永不丢。"""
        budget = budget or self.settings.llm_input_token_budget
        total = sum(estimate_tokens(message["content"]) for message in messages)
        while total > budget and len(messages) > 2:
            dropped = messages.pop(1)
            total -= estimate_tokens(dropped["content"])
        if total > budget:
            # 最后一层：压缩当前问题消息（画像可再砍）。
            # 逐次收紧：估算按消息独立取整，拼接后可能比预算多出 1-2 token。
            last = messages[-1]
            system_tokens = estimate_tokens(messages[0]["content"])
            allowed = max(64, budget - system_tokens)
            last["content"] = truncate_to_tokens(last["content"], allowed)
            total = sum(estimate_tokens(message["content"]) for message in messages)
            while total > budget and allowed > 64:
                allowed = max(64, allowed - (total - budget) - 1)
                last["content"] = truncate_to_tokens(last["content"], allowed)
                total = sum(estimate_tokens(message["content"]) for message in messages)
        return messages


def _column_digest(column: Any, *, include_enums: bool = True) -> str:
    parts = [f"{column.name} ({column.semantic_type}, {column.dtype})"]
    temporal = column.temporal
    if temporal:
        parts.append(
            "格式 {fmt}/{granularity}粒度；{min} ~ {max}；{count} 个周期".format(
                fmt=temporal.get("format") or "未知",
                granularity=temporal.get("granularity") or "未知",
                min=temporal.get("min") or "?",
                max=temporal.get("max") or "?",
                count=temporal.get("period_count"),
            )
        )
    categorical = column.categorical
    if categorical and include_enums:
        values = categorical.get("values") or []
        names = "、".join(str(item.get("value")) for item in values[:12] if isinstance(item, dict))
        suffix = "…" if categorical.get("truncated") or len(values) > 12 else ""
        parts.append(f"取值：{names}{suffix}（共 {categorical.get('cardinality')} 个）")
    metric = column.metric
    if metric:
        parts.append(
            f"{metric.get('metric_kind')}；默认聚合 {metric.get('default_agg')}；单位 {metric.get('unit_guess')}"
        )
    synonyms = column.synonyms
    if synonyms:
        parts.append("同义词：" + "、".join(synonyms[:6]))
    return "；".join(parts)


def _format_filters(filters: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    for item in filters:
        column = item.get("column")
        op = item.get("op")
        value = item.get("value")
        if not column:
            continue
        if isinstance(value, list):
            shown = "、".join(str(entry) for entry in value[:8])
        else:
            shown = str(value)
        lines.append(f"- {column} {op} {shown}")
    return "\n".join(lines)


__all__ = ["ANSWER_SYSTEM_PROMPT", "PLAN_SYSTEM_PROMPT", "ContextBuilder"]
