"""Execution 执行（P1 交付）。

职责：计划校验 → 确定性编译 DuckDB SQL → 执行 → 结果规整（≤50 行 × ≤10 列）。
接口见 ``app.domain.interfaces.ExecutionService``。P0 仅保留接口锚点。
"""
