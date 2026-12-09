"""Ingestion 接入层：解析器、表头识别、类型推断、DuckDB 装载与快照。"""

from app.domain.ingestion.service import IngestionServiceImpl

__all__ = ["IngestionServiceImpl"]
