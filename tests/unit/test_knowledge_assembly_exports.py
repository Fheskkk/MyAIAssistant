"""知识域装配面的导出契约。

回归的是第二轮验收的 P1：`src/main.py` 用包面引用 `knowledge_unit.load_library_plans`，
但 `src/knowledge/__init__.py` 没有导出它（实现一直在 `src/knowledge/config.py`），
导致启动时知识库实体面装配失败、A9a 端点整体 503（图库/知识库页面不可用）。

这里守两件事：
1. 包面必须导出 `load_library_plans`，且与 config 里的是同一个对象（单一来源，不是复制）；
2. `main.py` 里所有 `knowledge_unit.<name>` 引用都必须真实存在——以后再加装配点也拦得住。
"""

from __future__ import annotations

import re
from pathlib import Path

from src import knowledge as knowledge_unit
from src.knowledge import config as knowledge_config

_MAIN_PATH = Path(__file__).resolve().parents[2] / "src" / "main.py"


def test_package_reexports_load_library_plans():
    assert hasattr(knowledge_unit, "load_library_plans")
    assert "load_library_plans" in knowledge_unit.__all__
    # 单一来源：包面只是转出，实现仍在 config（不是另写一份）
    assert knowledge_unit.load_library_plans is knowledge_config.load_library_plans


def test_every_knowledge_unit_attribute_used_in_main_exists():
    source = _MAIN_PATH.read_text(encoding="utf-8")
    used = sorted(set(re.findall(r"knowledge_unit\.([A-Za-z_][A-Za-z0-9_]*)", source)))
    assert used, "装配根应当仍然通过 knowledge_unit 包面引用知识域"
    missing = [name for name in used if not hasattr(knowledge_unit, name)]
    assert missing == [], f"src/main.py 引用了知识域不存在的导出：{missing}"
