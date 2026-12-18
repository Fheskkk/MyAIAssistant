"""common/source_paths.py 单元测试：来源路径归一（知识库与来源治理共用）。"""

from __future__ import annotations

import pytest

from src.common.source_paths import normalize_path


@pytest.mark.parametrize(("value", "expected"), [
    ("notes/a.md", "notes/a.md"),
    ("  notes\\sub\\a.md ", "notes/sub/a.md"),   # 反斜杠与首尾空白
    ("./notes/a.md", "notes/a.md"),              # 去 ./ 前缀
    ("/notes/a.md/", "notes/a.md"),              # 去首尾分隔符
    ("notes//a.md", "notes/a.md"),
    (".", ""),
    ("", ""),
    (None, ""),
])
def test_normalize_path(value, expected):
    assert normalize_path(value) == expected
