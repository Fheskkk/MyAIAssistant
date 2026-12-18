"""知识库逐库检索/生成方案装载测试（合成配置，不读真实 configs）。"""

from __future__ import annotations

import yaml

from src.common.config_lifecycle import semantic_problems
from src.knowledge.config import load_library_plans


def _write(path, document: dict) -> None:
    path.write_text(yaml.safe_dump(document, allow_unicode=True), encoding="utf-8")


def test_library_plan_inherits_global_and_local_override(tmp_path):
    tracked = tmp_path / "knowledge.yaml"
    local = tmp_path / "knowledge.local.yaml"
    _write(tracked, {
        "knowledge": {
            "retrieval": {
                "bm25": True,
                "vector": True,
                "rrf_k": 60,
                "bm25_k1": 1.5,
                "bm25_b": 0.75,
                "rerank": True,
                "rerank_candidates": 10,
                "rerank_oversample": 3,
                "top_k": 5,
            },
            "generation": {"role": "chat", "system_prompt": "", "max_context_chars": 4000},
            "libraries": {
                "notes": {
                    "name": "笔记",
                    "retrieval": {"rerank": False, "top_k": 2},
                    "generation": {"system_prompt": "优先引用笔记。"},
                },
            },
        },
    })
    _write(local, {"knowledge": {}})

    plans = load_library_plans(tracked_path=tracked, local_path=local)
    assert set(plans) == {"default", "notes"}
    default = plans["default"]
    assert default.retrieval.rrf_k == 60 and default.generation.role == "chat"
    notes = plans["notes"]
    assert notes.name == "笔记"
    assert notes.retrieval.bm25 is True           # 继承全局
    assert notes.retrieval.vector is True         # 继承全局
    assert notes.retrieval.rerank is False        # 逐库差异键
    assert notes.retrieval.top_k == 2
    assert notes.generation.system_prompt == "优先引用笔记。"
    assert notes.generation.max_context_chars == 4000


def test_local_libraries_map_replaces_tracked_entries(tmp_path):
    """覆盖层写 libraries 时整段替换（与既有 knowledge 段逐键继承一致）。"""
    tracked = tmp_path / "knowledge.yaml"
    local = tmp_path / "knowledge.local.yaml"
    _write(tracked, {
        "knowledge": {
            "libraries": {"notes": {"name": "笔记", "retrieval": {"rerank": False}}},
        },
    })
    _write(local, {
        "knowledge": {
            "libraries": {"notes": {"retrieval": {"bm25": False}}},
        },
    })
    notes = load_library_plans(tracked_path=tracked, local_path=local)["notes"]
    assert notes.name == "notes"                  # 本地条目未写 name → 回库标识
    assert notes.retrieval.bm25 is False
    assert notes.retrieval.rerank is True         # 本地条目未写 → 继承全局


def test_library_plan_invalid_values_fall_back(tmp_path):
    tracked = tmp_path / "knowledge.yaml"
    local = tmp_path / "knowledge.local.yaml"
    _write(tracked, {
        "knowledge": {
            "retrieval": {"top_k": 0, "unknown": 1},
            "libraries": {
                "notes": {
                    "retrieval": {"bm25": "yes", "top_k": -1},
                    "generation": {"role": "", "max_context_chars": 0},
                },
                "../bad": {"name": "非法"},
            },
        },
    })
    _write(local, {"knowledge": {}})

    plans = load_library_plans(tracked_path=tracked, local_path=local)
    assert "../bad" not in plans
    notes = plans["notes"]
    assert notes.retrieval.top_k == 5
    assert notes.retrieval.bm25 is True
    assert notes.generation.role == "chat"
    assert notes.generation.max_context_chars == 4000


def test_config_lifecycle_accepts_library_plans_and_rejects_unknown_keys(tmp_path):
    valid = {
        "knowledge": {
            "retrieval": {"bm25": True, "top_k": 3},
            "generation": {"role": "chat", "system_prompt": "x", "max_context_chars": 100},
            "libraries": {
                "notes": {
                    "retrieval": {"rerank": False},
                    "generation": {"role": "chat"},
                },
            },
        },
    }
    assert semantic_problems("knowledge", valid, set()) == []

    invalid = {
        "knowledge": {
            "retrieval": {"top_k": 0, "bad": 1},
            "libraries": {"notes": {"retrieval": {"vector": "no"}}},
        },
    }
    problems = semantic_problems("knowledge", invalid, set())
    assert any("knowledge.retrieval.top_k" in item for item in problems)
    assert any("knowledge.retrieval 含未知键 bad" in item for item in problems)
    assert any("knowledge.libraries.notes.retrieval.vector" in item for item in problems)
