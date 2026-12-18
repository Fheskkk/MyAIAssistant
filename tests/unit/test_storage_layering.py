"""分层守卫：storage 不得反向依赖上层领域（knowledge / projections / diary）。

A1 的约束是「storage 不认识上层领域」：禁止 import，包括函数体内的局部导入。
本测试在 AST 层扫描 ``src/storage`` 全部模块，任何反向依赖立即失败。
"""

from __future__ import annotations

import ast
from pathlib import Path

STORAGE_DIR = Path(__file__).resolve().parents[2] / "src" / "storage"
FORBIDDEN_PREFIXES = ("src.knowledge", "src.projections", "src.diary")


def _imported_modules(tree: ast.AST) -> list[str]:
    """收集文件内全部 import 目标（含函数内局部导入）。"""
    modules: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.append(node.module)
    return modules


def test_storage_has_no_reverse_domain_imports():
    offenders: list[str] = []
    for path in sorted(STORAGE_DIR.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for module in _imported_modules(tree):
            if module.startswith(FORBIDDEN_PREFIXES):
                offenders.append(f"{path.name}: {module}")
    assert offenders == [], "storage 出现反向依赖：" + ", ".join(offenders)


def test_knowledge_documents_module_lives_in_knowledge_domain():
    """知识文档权威面归知识域，storage 不再提供同名模块。"""
    assert (STORAGE_DIR.parent / "knowledge" / "documents.py").is_file()
    assert not (STORAGE_DIR / "pg_knowledge.py").exists()
