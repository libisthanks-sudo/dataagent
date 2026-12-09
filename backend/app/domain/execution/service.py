"""Execution 领域服务：validate → compile → execute。"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from app.config import Settings
from app.domain.execution.compiler import PlanCompiler
from app.domain.execution.executor import DuckDBExecutor
from app.domain.execution.plan import AnalysisPlan, parse_plan
from app.domain.execution.profile import DatasetProfile, build_dataset_profile
from app.domain.execution.validator import PlanValidator
from app.domain.interfaces import DatasetArtifact, ExecutionService, ExecutionStepResult


class ExecutionServiceImpl(ExecutionService):
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.validator = PlanValidator(settings)
        self.compiler = PlanCompiler(settings)
        self.executor = DuckDBExecutor(settings)

    # ------------------------------------------------------------------
    # 公共接口
    # ------------------------------------------------------------------
    def validate(self, plan: Mapping[str, Any], profile: Mapping[str, Any]) -> None:
        parsed = parse_plan(plan)
        self.validator.validate(parsed, build_dataset_profile(profile))

    def compile(self, plan: Mapping[str, Any], profile: Mapping[str, Any]) -> list[str]:
        parsed = parse_plan(plan)
        dataset = build_dataset_profile(profile)
        self.validator.validate(parsed, dataset)
        return self.compiler.compile(parsed, dataset)

    def execute(
        self,
        sqls: list[str],
        dataset: DatasetArtifact,
        *,
        step_ids: list[str] | None = None,
        step_types: list[str] | None = None,
        on_step_start: Callable[[int, str], None] | None = None,
        on_step_done: Callable[[ExecutionStepResult], None] | None = None,
    ) -> list[ExecutionStepResult]:
        return self.executor.execute(
            sqls,
            dataset,
            step_ids=step_ids,
            step_types=step_types,
            on_step_start=on_step_start,
            on_step_done=on_step_done,
        )

    # -- 供编排层直接使用的便捷入口 -------------------------------------
    def validate_plan(self, plan: AnalysisPlan, dataset: DatasetProfile) -> None:
        self.validator.validate(plan, dataset)

    def compile_plan(self, plan: AnalysisPlan, dataset: DatasetProfile) -> list[str]:
        return self.compiler.compile(plan, dataset)


__all__ = ["ExecutionServiceImpl"]
