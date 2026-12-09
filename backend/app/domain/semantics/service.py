"""Semantics 领域服务：画像 + 自然语言 → 列解析。"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from app.config import Settings
from app.domain.interfaces import (
    ColumnRef,
    DatasetArtifact,
    SemanticsService,
    TableProfileData,
)
from app.domain.semantics.profiler import Profiler
from app.domain.semantics.synonyms import resolve_column


class SemanticsServiceImpl(SemanticsService):
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.profiler = Profiler(settings)

    def profile(self, artifact: DatasetArtifact) -> list[TableProfileData]:
        return self.profiler.profile(artifact.tables)

    def resolve_column(
        self, phrase: str, profiles: Iterable[Mapping[str, Any]]
    ) -> ColumnRef | None:
        return resolve_column(phrase, profiles)
