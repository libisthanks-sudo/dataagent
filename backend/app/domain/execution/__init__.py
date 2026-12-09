"""Execution 执行：分析计划 DSL、校验、确定性编译与 DuckDB 执行。

职责：计划校验 → 确定性编译 DuckDB SQL → 执行 → 结果规整（≤50 行 × ≤10 列）。
接口见 ``app.domain.interfaces.ExecutionService``。
"""

from app.domain.execution.compiler import PlanCompiler
from app.domain.execution.executor import DuckDBExecutor
from app.domain.execution.plan import (
    AnalysisPlan,
    FilterCondition,
    MetricSpec,
    parse_plan,
    plan_hash,
    plan_preview,
    plan_summary,
    plan_to_dict,
    step_ids,
    step_summary,
)
from app.domain.execution.profile import DatasetProfile, build_dataset_profile
from app.domain.execution.service import ExecutionServiceImpl
from app.domain.execution.validator import PlanValidator

__all__ = [
    "AnalysisPlan",
    "DatasetProfile",
    "DuckDBExecutor",
    "ExecutionServiceImpl",
    "FilterCondition",
    "MetricSpec",
    "PlanCompiler",
    "PlanValidator",
    "build_dataset_profile",
    "parse_plan",
    "plan_hash",
    "plan_preview",
    "plan_summary",
    "plan_to_dict",
    "step_ids",
    "step_summary",
]
