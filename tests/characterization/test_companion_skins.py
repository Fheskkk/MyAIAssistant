"""companion 配置装载基线（companion.yaml 叠 companion.local.yaml）。

冻结的行为：
- 本机覆盖层能开启形象、改选中的形象 id，并给情绪词典加词而不丢出厂词；
- active_skin 只是「当前选中的形象 id」：它指向没有目录的 id，或覆盖层里还留着
  已不使用的 skins 表时，装载照常成功（形象是否存在由 avatars/ 目录判定）。
"""

from __future__ import annotations

import textwrap

from src.companion.skins import load_companion

TRACKED_YAML = textwrap.dedent(
    """
    config_version: 1
    enabled: false
    active_skin: ""
    lexicon:
      joy: ["好棒", "哈哈"]
      sad: ["难过"]
    """
)


def _configs(tmp_path, local_yaml: str):
    (tmp_path / "companion.yaml").write_text(TRACKED_YAML, encoding="utf-8")
    (tmp_path / "companion.local.yaml").write_text(local_yaml, encoding="utf-8")
    return tmp_path


def test_local_overlay_enables_selects_avatar_and_extends_lexicon(tmp_path):
    local = textwrap.dedent(
        """
        enabled: true
        active_skin: alpha
        lexicon:
          joy: ["哈哈", "太棒了"]
          surprise: ["竟然"]
        """
    )

    config = load_companion(_configs(tmp_path, local))

    assert config["enabled"] is True
    assert config["active_skin"] == "alpha"
    # 覆盖层的词按族追加：不丢出厂词、不重复；新族直接带入。
    assert config["lexicon"]["joy"] == ["好棒", "哈哈", "太棒了"]
    assert config["lexicon"]["sad"] == ["难过"]
    assert config["lexicon"]["surprise"] == ["竟然"]


def test_leftover_skins_table_and_unregistered_active_skin_do_not_break_loading(tmp_path):
    """覆盖层里残留的 skins 表、指向没有目录的 active_skin 都不影响装载：
    形象是否存在由 avatars/ 目录判定；装载失败会让情绪词典跟着失效。"""
    local = textwrap.dedent(
        """
        enabled: true
        active_skin: hiyori
        skins:
          hiyori:
            id: hiyori
            display_name: 日和
        """
    )

    config = load_companion(_configs(tmp_path, local))

    assert config["enabled"] is True
    assert config["active_skin"] == "hiyori"
    assert config["lexicon"]["joy"] == ["好棒", "哈哈"]
