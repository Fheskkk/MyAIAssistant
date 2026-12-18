"""soul_rewrite_intent 写入校验：意图必须带非空 rewrites（空改写意图不得落账）。"""

from __future__ import annotations

import pytest

from src.events import validate_payload


def test_intent_with_empty_rewrites_is_rejected():
    payload = dict(
        rewrites=[],
        base_sha={}, result_sha={},
        cursor_to=['2026-12-13', 10],
        model='controlled',
    )

    with pytest.raises(ValueError):
        validate_payload('soul_rewrite_intent', payload)
