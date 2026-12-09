"""模块边界测试：domain 模块单向依赖（架构文档 2.11）。"""

from __future__ import annotations

import ast
from pathlib import Path

import app as app_package

DOMAIN_ROOT = Path(app_package.__file__).parent / "domain"

# 允许的跨领域依赖（架构文档 2.11）：
# - ingestion → semantics（解析后触发画像）
# - orchestrator → {semantics, execution, insight, trust, presentation, platform}
ALLOWED_CROSS_DOMAIN: dict[str, set[str]] = {
    "ingestion": {"semantics"},
    "semantics": set(),
    "platform": set(),
    "orchestrator": {"semantics", "execution", "insight", "trust", "presentation", "platform"},
    "execution": set(),
    "insight": set(),
    "trust": set(),
    "presentation": set(),
}


def _module_imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            modules.add(node.module)
    return modules


def test_domain_modules_do_not_import_api() -> None:
    violations: list[str] = []
    for path in DOMAIN_ROOT.rglob("*.py"):
        for module in _module_imports(path):
            if module == "app.api" or module.startswith("app.api."):
                violations.append(f"{path.relative_to(DOMAIN_ROOT)} imports {module}")
    assert not violations, "\n".join(violations)


def test_domain_dependencies_are_one_way() -> None:
    violations: list[str] = []
    for package_dir in sorted(p for p in DOMAIN_ROOT.iterdir() if p.is_dir()):
        own = package_dir.name
        allowed = ALLOWED_CROSS_DOMAIN.get(own, set())
        for path in package_dir.rglob("*.py"):
            for module in _module_imports(path):
                if not module.startswith("app.domain."):
                    continue
                parts = module.split(".")
                if len(parts) < 3:
                    continue
                target = parts[2]
                if target in {own, "interfaces"}:
                    continue
                if target not in allowed:
                    violations.append(
                        f"{own}/{path.name} imports {module}（允许：{sorted(allowed)}）"
                    )
    assert not violations, "\n".join(violations)


def test_ingestion_may_import_semantics() -> None:
    """确认允许方向的依赖确实存在（解析后触发画像），防止误删接口。"""
    ingestion_root = DOMAIN_ROOT / "ingestion"
    imports = set()
    for path in ingestion_root.rglob("*.py"):
        imports |= _module_imports(path)
    assert any(module.startswith("app.domain.semantics") for module in imports)
