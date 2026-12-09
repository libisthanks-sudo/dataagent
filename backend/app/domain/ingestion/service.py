"""Ingestion 接入服务：上传校验 → 解析 → DuckDB 建表 → Parquet 快照 → 触发画像。

设计要点：
- xlsx 走可插拔工作簿解析器（openpyxl read_only / calamine），流式写入；
- csv 走 DuckDB ``read_csv_auto``（表头识别与类型推断由 DuckDB 完成）；
- 脏值不静默：单列转换失败率超过阈值直接报错，否则逐列写入解析报告；
- 每张表落 Parquet 快照（会话锁版本、回放与执行引擎的输入）。
"""

from __future__ import annotations

import codecs
import os
import shutil
import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from app.config import Settings
from app.domain.ingestion.header import detect_header
from app.domain.ingestion.parsers import (
    ArrowSheetStream,
    ArrowWorkbookParser,
    SheetStream,
    WorkbookParser,
    create_workbook_parser,
)
from app.domain.ingestion.type_inference import (
    KIND_TO_DUCKDB,
    InferredColumn,
    coerce_arrow_column,
    coerce_column_to_arrow,
    infer_column,
    is_empty,
)
from app.domain.interfaces import (
    DatasetArtifact,
    DatasetSource,
    IngestionResult,
    IngestionService,
    ParsedTableInfo,
    SemanticsService,
    StorageService,
    TableArtifact,
)
from app.domain.semantics.profiler import duckdb_type_to_dtype, quote_ident, quote_literal
from app.errors import ParseError, UnsupportedMediaTypeError

_INSERT_BATCH_ROWS = 200_000
_ENCODING_PROBE_BYTES = 1024 * 1024


class IngestionServiceImpl(IngestionService):
    def __init__(
        self,
        storage: StorageService,
        semantics: SemanticsService,
        settings: Settings,
        parser: WorkbookParser | None = None,
    ) -> None:
        self.storage = storage
        self.semantics = semantics
        self.settings = settings
        self._parser = parser

    @property
    def parser(self) -> WorkbookParser:
        if self._parser is None:
            self._parser = create_workbook_parser(self.settings.xlsx_parser)
        return self._parser

    # ------------------------------------------------------------------
    # 公共接口
    # ------------------------------------------------------------------
    def parse_file(self, path: Path) -> list[ParsedTableInfo]:
        """轻量解析摘要（不落盘），用于上传前校验/诊断。"""
        path = Path(path)
        if path.suffix.lower() == ".csv":
            conn = duckdb.connect()
            try:
                conn.execute(
                    f"CREATE VIEW __csv AS SELECT * FROM "
                    f"read_csv_auto({quote_literal(str(path))}, sample_size=100000)"
                )
                row_count = int(conn.execute("SELECT count(*) FROM __csv").fetchone()[0])  # type: ignore[index]
                column_count = len(conn.execute("DESCRIBE __csv").fetchall())
            except duckdb.Error as exc:
                raise ParseError(f"CSV 解析失败：{exc}") from exc
            finally:
                conn.close()
            return [ParsedTableInfo(name=path.stem, row_count=row_count, column_count=column_count)]

        infos: list[ParsedTableInfo] = []
        for sheet in self.parser.iter_sheets(path):
            non_empty = 0
            width = 0
            for raw in sheet.rows:
                if any(not is_empty(value) for value in raw):
                    non_empty += 1
                    width = max(width, len(raw))
            infos.append(
                ParsedTableInfo(
                    name=sheet.name,
                    row_count=max(0, non_empty - 1),
                    column_count=width,
                )
            )
        return infos

    def build_dataset(self, source: DatasetSource) -> IngestionResult:
        started = time.perf_counter()
        dataset_id = str(uuid.uuid4())
        try:
            if source.file_type not in {"xlsx", "csv"}:
                raise UnsupportedMediaTypeError(f"不支持的文件类型：{source.file_type}")
            self._validate_signature(source.upload_path, source.file_type)

            conn = duckdb.connect()
            try:
                conn.execute("SET TimeZone='UTC'")
                if source.file_type == "csv":
                    artifacts, parsed_tables, table_reports, parser_name, csv_report = (
                        self._ingest_csv(conn, source, dataset_id)
                    )
                elif hasattr(self.parser, "iter_arrow_sheets"):
                    artifacts, parsed_tables, table_reports = self._ingest_workbook_arrow(
                        source, dataset_id
                    )
                    parser_name = getattr(self.parser, "name", "unknown")
                    csv_report = {}
                else:
                    artifacts, parsed_tables, table_reports = self._ingest_workbook(
                        conn, source, dataset_id
                    )
                    parser_name = getattr(self.parser, "name", "unknown")
                    csv_report = {}

                if not artifacts:
                    raise ParseError("文件中没有可解析的数据行（所有 Sheet 为空或只有表头）")

                # 原始文件归位（供导出 / 审计），快照已落盘
                self.storage.store_original(dataset_id, source.upload_path, f".{source.file_type}")
            finally:
                conn.close()

            artifact = DatasetArtifact(dataset_id=dataset_id, version=1, tables=artifacts)
            profiles = self.semantics.profile(artifact)
        except Exception:
            self.storage.delete_dataset(dataset_id)
            self.storage.delete_file(Path(source.upload_path))
            raise

        duration_ms = int((time.perf_counter() - started) * 1000)
        total_rows = sum(table.row_count for table in artifacts)
        report: dict[str, Any] = {
            "generated_at": datetime.now(UTC).isoformat(),
            "duration_ms": duration_ms,
            "parser": parser_name,
            "file_type": source.file_type,
            "total_rows": total_rows,
            "tables": table_reports,
            "warnings": [warning for item in table_reports for warning in item.get("warnings", [])],
            **csv_report,
        }
        return IngestionResult(
            dataset=artifact,
            parsed_tables=parsed_tables,
            parse_report=report,
            profiles=profiles,
        )

    @staticmethod
    def _validate_signature(path: Path, file_type: str) -> None:
        """魔数校验：xlsx 必须是 zip 容器；csv 不能是二进制文件。"""
        with Path(path).open("rb") as handle:
            head = handle.read(8192)
        if file_type == "xlsx":
            if not head.startswith(b"PK"):
                raise UnsupportedMediaTypeError(
                    "文件内容不是有效的 .xlsx（Excel 2007+）格式",
                )
        elif b"\x00" in head:
            raise UnsupportedMediaTypeError("文件内容不是有效的文本 CSV")

    # ------------------------------------------------------------------
    # xlsx
    # ------------------------------------------------------------------
    def _ingest_workbook(
        self,
        conn: duckdb.DuckDBPyConnection,
        source: DatasetSource,
        dataset_id: str,
    ) -> tuple[list[TableArtifact], list[ParsedTableInfo], list[dict[str, Any]]]:
        artifacts: list[TableArtifact] = []
        parsed_tables: list[ParsedTableInfo] = []
        table_reports: list[dict[str, Any]] = []

        for sheet in self.parser.iter_sheets(source.upload_path):
            if sheet.hidden:
                table_reports.append(
                    {
                        "name": sheet.name,
                        "hidden": True,
                        "row_count": 0,
                        "column_count": 0,
                        "skipped": True,
                        "warnings": ["已跳过隐藏 Sheet"],
                    }
                )
                continue
            outcome = self._ingest_sheet(
                conn, sheet, dataset_id, position=len(artifacts) + 1, file_stem=source.name
            )
            if outcome is None:
                table_reports.append(
                    {
                        "name": sheet.name,
                        "hidden": False,
                        "row_count": 0,
                        "column_count": 0,
                        "skipped": True,
                        "warnings": ["Sheet 无数据行，已跳过"],
                    }
                )
                continue
            artifact, parsed, report = outcome
            artifacts.append(artifact)
            parsed_tables.append(parsed)
            table_reports.append(report)
        return artifacts, parsed_tables, table_reports

    # ------------------------------------------------------------------
    # xlsx 列式快速路径（fastexcel → Arrow，避免逐单元格 Python 转换）
    # ------------------------------------------------------------------
    def _ingest_workbook_arrow(
        self,
        source: DatasetSource,
        dataset_id: str,
    ) -> tuple[list[TableArtifact], list[ParsedTableInfo], list[dict[str, Any]]]:
        artifacts: list[TableArtifact] = []
        parsed_tables: list[ParsedTableInfo] = []
        table_reports: list[dict[str, Any]] = []
        parser: ArrowWorkbookParser = self.parser  # type: ignore[assignment]

        for sheet in parser.iter_arrow_sheets(
            source.upload_path, scan_rows=self.settings.header_scan_rows
        ):
            if sheet.hidden:
                table_reports.append(
                    {
                        "name": sheet.name,
                        "hidden": True,
                        "row_count": 0,
                        "column_count": 0,
                        "skipped": True,
                        "warnings": ["已跳过隐藏 Sheet"],
                    }
                )
                continue
            outcome = self._ingest_sheet_arrow(
                sheet,
                dataset_id,
                position=len(artifacts) + 1,
                file_stem=source.name,
            )
            if outcome is None:
                table_reports.append(
                    {
                        "name": sheet.name,
                        "hidden": False,
                        "row_count": 0,
                        "column_count": 0,
                        "skipped": True,
                        "warnings": ["Sheet 无数据行，已跳过"],
                    }
                )
                continue
            artifact, parsed, report = outcome
            artifacts.append(artifact)
            parsed_tables.append(parsed)
            table_reports.append(report)
        return artifacts, parsed_tables, table_reports

    def _ingest_sheet_arrow(
        self,
        sheet: ArrowSheetStream,
        dataset_id: str,
        *,
        position: int,
        file_stem: str,
    ) -> tuple[TableArtifact, ParsedTableInfo, dict[str, Any]] | None:
        scanned = list(sheet.scan_rows)
        if not scanned:
            return None
        width = max(len(row) for row in scanned)
        scanned = [self._fit_width(row, width) for row in scanned]
        decision = detect_header(scanned, scan_limit=self.settings.header_scan_rows)
        if not decision.columns:
            return None
        warnings: list[str] = list(decision.warnings)

        # 去掉扫描窗口内完全为空的尾部列（与行流路径口径一致）
        keep = 0
        for index in range(width):
            if any(not is_empty(row[index]) for row in scanned):
                keep = index + 1
        keep = max(keep, 1)
        column_names = decision.columns[:keep]

        header_row: int | None = None
        if decision.header_index is not None:
            absolute = sheet.absolute_row_numbers
            header_row = (
                absolute[decision.header_index]
                if decision.header_index < len(absolute)
                else decision.header_index
            )

        table = sheet.read_arrow(header_row, keep)
        extra_cells = 0
        total_width = table.num_columns
        if total_width > keep:
            extra_cells = _non_empty_row_count(table, keep, total_width)
            if extra_cells:
                warnings.append(
                    f"{extra_cells} 行存在超出表宽的单元格，已截断（请检查表头是否错位）"
                )
            table = table.select(list(range(keep)))
        elif total_width < keep:
            arrays = [table.column(index) for index in range(total_width)]
            arrays.extend(pa.nulls(table.num_rows, pa.string()) for _ in range(keep - total_width))
            table = pa.Table.from_arrays(arrays, names=column_names)
        empty_rows = 0
        if table.num_rows:
            empty_mask = _empty_row_mask(table)
            empty_rows = int(pc.sum(pc.cast(empty_mask, pa.int64())).as_py() or 0)
            if empty_rows:
                table = table.filter(pc.invert(empty_mask))
                warnings.append(f"已跳过 {empty_rows} 个空行")
        if table.num_rows == 0:
            return None
        table = table.rename_columns(column_names)

        sample = table.slice(0, self.settings.infer_sample_rows)
        columns = [
            infer_column(name, _inference_values(sample.column(index)))
            for index, name in enumerate(column_names)
        ]

        failures = [0] * len(columns)
        attempted = [0] * len(columns)
        examples: dict[int, list[str]] = {}
        arrays: list[pa.Array] = []
        for index, column in enumerate(columns):
            array, failed, tried, failed_examples = coerce_arrow_column(column, table.column(index))
            arrays.append(array)
            if failed:
                failures[index] += failed
                attempted[index] += tried
                if failed_examples and index not in examples:
                    examples[index] = failed_examples

        for index, column in enumerate(columns):
            if not attempted[index]:
                continue
            ratio = failures[index] / attempted[index]
            if ratio > self.settings.max_coercion_failure_ratio:
                raise ParseError(
                    f"列「{column.name}」有 {failures[index]}/{attempted[index]} 个值无法解析为 "
                    f"{column.kind}，超过容忍阈值，请修正文件后重试",
                    details={
                        "column": column.name,
                        "failed": failures[index],
                        "attempted": attempted[index],
                        "examples": examples.get(index, []),
                    },
                )
            if failures[index]:
                warnings.append(
                    f"列「{column.name}」有 {failures[index]}/{attempted[index]} 个值无法解析为 "
                    f"{column.kind}，已置空（示例：{'；'.join(examples.get(index, [])[:3])}）"
                )

        final_table = pa.Table.from_arrays(arrays, names=column_names)
        internal_name = f"table_{position}"
        parquet_path = self.storage.parquet_path(dataset_id, internal_name)
        pq.write_table(final_table, parquet_path, compression="ZSTD")

        display_name = (sheet.name or file_stem).strip()[:255] or file_stem
        artifact = TableArtifact(
            position=position,
            name=display_name,
            internal_name=internal_name,
            parquet_path=parquet_path,
            row_count=final_table.num_rows,
            columns=[
                {
                    "name": column.name,
                    "dtype": column.kind,
                    "temporal_format": column.temporal_format,
                }
                for column in columns
            ],
        )
        skipped_rows = sheet.leading_empty_rows + (
            decision.header_index if decision.header_index is not None else 0
        )
        parsed = ParsedTableInfo(
            name=display_name,
            row_count=final_table.num_rows,
            column_count=len(columns),
            skipped_rows=skipped_rows,
            warnings=warnings,
        )
        report = {
            "name": display_name,
            "internal_name": internal_name,
            "row_count": final_table.num_rows,
            "column_count": len(columns),
            "skipped_rows": skipped_rows,
            "empty_rows": empty_rows,
            "extra_cells": extra_cells,
            "hidden": False,
            "warnings": warnings,
            "parser": getattr(self.parser, "name", "unknown"),
        }
        return artifact, parsed, report

    def _ingest_sheet(
        self,
        conn: duckdb.DuckDBPyConnection,
        sheet: SheetStream,
        dataset_id: str,
        *,
        position: int,
        file_stem: str,
    ) -> tuple[TableArtifact, ParsedTableInfo, dict[str, Any]] | None:
        rows_iter = iter(sheet.rows)
        counters = {"empty_rows": 0, "extra_cells": 0, "leading_empty": 0}
        warnings: list[str] = []

        scanned: list[list[Any]] = []
        while len(scanned) < self.settings.header_scan_rows:
            try:
                raw = next(rows_iter)
            except StopIteration:
                break
            row = list(raw)
            if all(is_empty(value) for value in row):
                counters["leading_empty"] += 1
                continue
            scanned.append(row)
        if not scanned:
            return None

        width = max(len(row) for row in scanned)
        scanned = [self._fit_width(row, width) for row in scanned]
        decision = detect_header(scanned, scan_limit=self.settings.header_scan_rows)
        if not decision.columns:
            return None
        warnings.extend(decision.warnings)

        # 去掉扫描窗口内完全为空的尾部列
        keep = 0
        for index in range(width):
            if any(not is_empty(row[index]) for row in scanned):
                keep = index + 1
        keep = max(keep, 1)
        column_names = decision.columns[:keep]
        width = keep
        scanned = [row[:width] for row in scanned]

        if decision.header_index is None:
            data_rows_from_scan = scanned
        else:
            data_rows_from_scan = scanned[decision.header_index + 1 :]

        # 只有前 infer_sample_rows 行参与类型推断；扫描窗口多读出的行先挂起，稍后一并写入
        buffer: list[list[Any]] = list(data_rows_from_scan[: self.settings.infer_sample_rows])
        pending_rows: list[list[Any]] = list(data_rows_from_scan[self.settings.infer_sample_rows :])
        while len(buffer) < self.settings.infer_sample_rows:
            try:
                raw = next(rows_iter)
            except StopIteration:
                break
            row = self._normalize_stream_row(raw, width, counters)
            if row is not None:
                buffer.append(row)
        if not buffer:
            return None  # 只有表头，跳过

        columns = [
            infer_column(name, [row[index] for row in buffer])
            for index, name in enumerate(column_names)
        ]
        internal_name = f"table_{position}"
        self._create_table(conn, internal_name, columns)
        failures, attempted, examples = self._insert_rows(
            conn, internal_name, columns, buffer + pending_rows, rows_iter, width, counters
        )

        for index, column in enumerate(columns):
            if not attempted[index]:
                continue
            ratio = failures[index] / attempted[index]
            if ratio > self.settings.max_coercion_failure_ratio:
                raise ParseError(
                    f"列「{column.name}」有 {failures[index]}/{attempted[index]} 个值无法解析为 "
                    f"{column.kind}，超过容忍阈值，请修正文件后重试",
                    details={
                        "column": column.name,
                        "failed": failures[index],
                        "attempted": attempted[index],
                        "examples": examples.get(index, []),
                    },
                )
            if failures[index]:
                warnings.append(
                    f"列「{column.name}」有 {failures[index]}/{attempted[index]} 个值无法解析为 "
                    f"{column.kind}，已置空（示例：{'；'.join(examples.get(index, [])[:3])}）"
                )
        if counters["empty_rows"]:
            warnings.append(f"已跳过 {counters['empty_rows']} 个空行")
        if counters["extra_cells"]:
            warnings.append(
                f"{counters['extra_cells']} 行存在超出表宽的单元格，已截断（请检查表头是否错位）"
            )

        row_count = int(
            conn.execute(f"SELECT count(*) FROM {quote_ident(internal_name)}").fetchone()[0]  # type: ignore[index]
        )
        parquet_path = self.storage.parquet_path(dataset_id, internal_name)
        conn.execute(
            f"COPY {quote_ident(internal_name)} TO {quote_literal(str(parquet_path))} "
            f"(FORMAT PARQUET, COMPRESSION ZSTD)"
        )

        display_name = (sheet.name or file_stem).strip()[:255] or file_stem
        artifact = TableArtifact(
            position=position,
            name=display_name,
            internal_name=internal_name,
            parquet_path=parquet_path,
            row_count=row_count,
            columns=[
                {
                    "name": column.name,
                    "dtype": column.kind,
                    "temporal_format": column.temporal_format,
                }
                for column in columns
            ],
        )
        skipped_rows = counters["leading_empty"] + (
            decision.header_index if decision.header_index is not None else 0
        )
        parsed = ParsedTableInfo(
            name=display_name,
            row_count=row_count,
            column_count=len(columns),
            skipped_rows=skipped_rows,
            warnings=warnings,
        )
        report = {
            "name": display_name,
            "internal_name": internal_name,
            "row_count": row_count,
            "column_count": len(columns),
            "skipped_rows": skipped_rows,
            "empty_rows": counters["empty_rows"],
            "extra_cells": counters["extra_cells"],
            "hidden": False,
            "warnings": warnings,
            "parser": getattr(self.parser, "name", "unknown"),
        }
        return artifact, parsed, report

    def _create_table(
        self,
        conn: duckdb.DuckDBPyConnection,
        internal_name: str,
        columns: list[InferredColumn],
    ) -> None:
        definitions = ", ".join(
            f"{quote_ident(column.name)} {KIND_TO_DUCKDB[column.kind]}" for column in columns
        )
        conn.execute(f"CREATE TABLE {quote_ident(internal_name)} ({definitions})")

    def _insert_rows(
        self,
        conn: duckdb.DuckDBPyConnection,
        internal_name: str,
        columns: list[InferredColumn],
        initial_rows: list[list[Any]],
        rows_iter: Iterator[list[Any]],
        width: int,
        counters: dict[str, int],
    ) -> tuple[list[int], list[int], dict[int, list[str]]]:
        failures = [0] * len(columns)
        attempted = [0] * len(columns)
        examples: dict[int, list[str]] = {}
        batch: list[list[Any]] = []
        register_name = f"__batch_{internal_name}"

        def flush() -> None:
            if not batch:
                return
            # 转置为列式后整列交给 Arrow 批量转换（快路径不走逐单元格 Python）
            values_by_column = list(zip(*batch, strict=False))
            arrays = []
            for index, column in enumerate(columns):
                array, failed, tried, failed_examples = coerce_column_to_arrow(
                    column, values_by_column[index]
                )
                arrays.append(array)
                if failed:
                    failures[index] += failed
                    attempted[index] += tried
                    if failed_examples and index not in examples:
                        examples[index] = failed_examples
            arrow_table = pa.Table.from_arrays(arrays, names=[c.name for c in columns])
            conn.register(register_name, arrow_table)
            try:
                conn.execute(
                    f"INSERT INTO {quote_ident(internal_name)} SELECT * FROM {register_name}"
                )
            finally:
                conn.unregister(register_name)
            batch.clear()

        for row in initial_rows:
            batch.append(row)
            if len(batch) >= _INSERT_BATCH_ROWS:
                flush()
        for raw in rows_iter:
            # 热路径：行宽一致时直接复用，避免逐行函数调用与拷贝
            if len(raw) == width:
                row = raw
            else:
                if len(raw) > width and any(not is_empty(value) for value in raw[width:]):
                    counters["extra_cells"] += 1
                row = raw[:width] + [None] * max(0, width - len(raw))
            if row and row[0] is None and row.count(None) == len(row):
                counters["empty_rows"] += 1
                continue
            batch.append(row)
            if len(batch) >= _INSERT_BATCH_ROWS:
                flush()
        flush()
        return failures, attempted, examples

    @staticmethod
    def _normalize_stream_row(
        raw: list[Any], width: int, counters: dict[str, int]
    ) -> list[Any] | None:
        """把流式行规整到表宽，过滤空行；返回 None 表示该行应跳过。"""
        if len(raw) == width:
            row = raw
        else:
            if len(raw) > width and any(not is_empty(value) for value in raw[width:]):
                counters["extra_cells"] += 1
            row = raw[:width] + [None] * max(0, width - len(raw))
        # 首列为 None 时做一次 O(n) 判空（正常数据行首列极少为空）
        if row and row[0] is None and row.count(None) == len(row):
            counters["empty_rows"] += 1
            return None
        return row

    @staticmethod
    def _fit_width(row: list[Any], width: int) -> list[Any]:
        if len(row) == width:
            return row
        if len(row) > width:
            return row[:width]
        return row + [None] * (width - len(row))

    # ------------------------------------------------------------------
    # csv
    # ------------------------------------------------------------------
    def _ingest_csv(
        self,
        conn: duckdb.DuckDBPyConnection,
        source: DatasetSource,
        dataset_id: str,
    ) -> tuple[
        list[TableArtifact], list[ParsedTableInfo], list[dict[str, Any]], str, dict[str, Any]
    ]:
        work_path, encoding, temp_path = self._normalize_csv_encoding(source.upload_path)
        internal_name = "table_1"
        try:
            conn.execute(
                f"CREATE TABLE {quote_ident(internal_name)} AS SELECT * FROM "
                f"read_csv_auto({quote_literal(str(work_path))}, sample_size=100000)"
            )
        except duckdb.Error as exc:
            raise ParseError(
                "CSV 解析失败，请确认文件是规范的逗号分隔文本",
                details={"reason": str(exc)},
            ) from exc
        finally:
            if temp_path is not None:
                Path(temp_path).unlink(missing_ok=True)

        describe = conn.execute(f"DESCRIBE {quote_ident(internal_name)}").fetchall()
        if not describe:
            raise ParseError("CSV 文件没有可解析的列")
        columns = [
            {
                "name": str(row[0]),
                "dtype": duckdb_type_to_dtype(str(row[1])),
                "temporal_format": None,
            }
            for row in describe
        ]
        row_count = int(
            conn.execute(f"SELECT count(*) FROM {quote_ident(internal_name)}").fetchone()[0]  # type: ignore[index]
        )
        if row_count == 0:
            raise ParseError("CSV 文件没有数据行（仅有表头或为空）")

        parquet_path = self.storage.parquet_path(dataset_id, internal_name)
        conn.execute(
            f"COPY {quote_ident(internal_name)} TO {quote_literal(str(parquet_path))} "
            f"(FORMAT PARQUET, COMPRESSION ZSTD)"
        )

        display_name = (source.name or Path(source.original_filename).stem)[:255]
        artifact = TableArtifact(
            position=1,
            name=display_name,
            internal_name=internal_name,
            parquet_path=parquet_path,
            row_count=row_count,
            columns=columns,
        )
        parsing_report: dict[str, Any] = {
            "name": display_name,
            "internal_name": internal_name,
            "row_count": row_count,
            "column_count": len(columns),
            "skipped_rows": 0,
            "hidden": False,
            "warnings": [],
            "parser": "duckdb-csv",
        }
        parsed = ParsedTableInfo(name=display_name, row_count=row_count, column_count=len(columns))
        extra = {"encoding": encoding}
        return [artifact], [parsed], [parsing_report], "duckdb-csv", extra

    @staticmethod
    def _normalize_csv_encoding(path: Path) -> tuple[Path, str, Path | None]:
        """UTF-8 / UTF-8 BOM / GB18030 归一化；返回（可读取路径, 编码, 临时文件）。"""
        path = Path(path)
        with path.open("rb") as fh:
            head = fh.read(_ENCODING_PROBE_BYTES)

        if head.startswith(codecs.BOM_UTF8):
            stripped = path.with_suffix(path.suffix + ".utf8")
            with path.open("rb") as source, stripped.open("wb") as target:
                source.seek(len(codecs.BOM_UTF8))
                shutil.copyfileobj(source, target)
            os.replace(stripped, path)
            return path, "utf-8-sig", None

        try:
            codecs.getincrementaldecoder("utf-8")().decode(head, final=False)
            return path, "utf-8", None
        except UnicodeDecodeError:
            pass

        temp_path = path.with_suffix(path.suffix + ".utf8")
        try:
            with (
                path.open("r", encoding="gb18030", errors="strict") as source,
                temp_path.open("w", encoding="utf-8", newline="") as target,
            ):
                shutil.copyfileobj(source, target)
        except UnicodeDecodeError as exc:
            temp_path.unlink(missing_ok=True)
            raise ParseError(
                "CSV 编码无法识别，请另存为 UTF-8 或 GB18030 后重试",
                details={"reason": str(exc)},
            ) from exc
        return temp_path, "gb18030", temp_path


def _inference_values(array: pa.Array) -> list[Any]:
    """类型推断样本：把整数值的浮点还原成 int。

    fastexcel 的数值列统一为 double（如 20260101、订单数 120）。旧
    openpyxl/calamine 路径对整数单元格返回 int，数字型时间（YYYYMMDD /
    Excel 序列号）识别依赖 int 类型，这里保持一致口径。
    """
    values = array.to_pylist()
    return [
        int(value) if isinstance(value, float) and value.is_integer() else value for value in values
    ]


def _empty_row_mask(table: pa.Table) -> pa.Array:
    """全列为空（null/空串）的行掩码（SQL 三值逻辑，null 不污染结果）。"""
    mask: pa.Array | None = None
    for column in table.columns:
        current = pc.is_null(column)
        if pa.types.is_string(column.type) or pa.types.is_large_string(column.type):
            current = pc.or_kleene(current, pc.equal(column, ""))
        mask = current if mask is None else pc.and_kleene(mask, current)
    if mask is None:  # 没有列：所有行都视为空
        return pa.array([True] * table.num_rows, type=pa.bool_())
    return pc.fill_null(mask, False)


def _non_empty_row_count(table: pa.Table, start: int, end: int) -> int:
    """表宽之外（keep..total_width）存在非空值的行数，用于显式告警。"""
    mask: pa.Array | None = None
    for index in range(start, end):
        column = table.column(index)
        current = pc.is_valid(column)
        if pa.types.is_string(column.type) or pa.types.is_large_string(column.type):
            current = pc.and_kleene(current, pc.not_equal(column, ""))
        mask = current if mask is None else pc.or_kleene(mask, current)
    if mask is None:
        return 0
    return int(pc.sum(pc.cast(pc.fill_null(mask, False), pa.int64())).as_py() or 0)


__all__ = ["IngestionServiceImpl"]
