"""提示词历史里的未完成回复标记。

冻结的契约：
- FoldedMessage(kind="message", role="assistant", incomplete=True) 渲染时在
  content 前加一个明确标记，提示模型这是被停止/中断的残篇，不是它已经说完的话；
- role 仍是 assistant（不是 system）：模型仍把它当作自己上一轮说过的话，只是带
  标记；
- 缺 incomplete（旧历史/默认 False）渲染不受影响，回归锚。
"""

from __future__ import annotations

from types import SimpleNamespace

from src.llm.translate import _INCOMPLETE_REPLY_MARK, translate
from src.projections.folded import FoldedMessage


def _ctx(history):
    return SimpleNamespace(system="灵魂", history=history, injected=[], current=None)


def test_translate_prefixes_incomplete_history_message_with_marker():
    entry = FoldedMessage(
        kind="message", role="assistant", content="部分",
        ts="2026-12-14T10:00:00+08:00", incomplete=True,
    )

    messages = translate(_ctx([entry]))

    assert messages[-1] == {"role": "assistant", "content": _INCOMPLETE_REPLY_MARK + "部分"}
    # 不只比对导入的常量：标记非空，且渲染结果字面以「【回复未完成」开头；常量被改成空串
    # 或换掉措辞时，上一条断言仍会通过，这两条才会失败
    assert _INCOMPLETE_REPLY_MARK
    assert messages[-1]["content"].startswith("【回复未完成")


def test_translate_does_not_mark_a_complete_history_message():
    entry = FoldedMessage(
        kind="message", role="assistant", content="完整回答",
        ts="2026-12-14T10:00:00+08:00",
    )

    messages = translate(_ctx([entry]))

    assert messages[-1] == {"role": "assistant", "content": "完整回答"}
