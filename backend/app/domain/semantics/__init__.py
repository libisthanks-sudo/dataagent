"""Semantics 语义层：列画像、同义词、NL→列解析。"""

from app.domain.semantics.inference import (
    ColumnFacts,
    SemanticDecision,
    classify_column,
    metric_details,
)
from app.domain.semantics.profiler import Profiler
from app.domain.semantics.service import SemanticsServiceImpl
from app.domain.semantics.synonyms import resolve_column, synonyms_for

__all__ = [
    "ColumnFacts",
    "Profiler",
    "SemanticDecision",
    "SemanticsServiceImpl",
    "classify_column",
    "metric_details",
    "resolve_column",
    "synonyms_for",
]
