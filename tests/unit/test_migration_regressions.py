"""Regressions for read-only releases."""

from __future__ import annotations


def test_seed_speech_local_uses_tracked_template_and_writable_target(tmp_path, monkeypatch):
    import src.main as main

    tracked = tmp_path / "release" / "configs"
    tracked.mkdir(parents=True)
    template = tracked / "speech.local.yaml.example"
    template.write_text("config_version: 1\n", encoding="utf-8")
    local = tmp_path / "writable-config"
    local.mkdir()
    monkeypatch.setattr(main.paths, "TRACKED_CONFIG_DIR", tracked)

    main._seed_speech_local(local)

    assert (local / "speech.local.yaml").read_text(encoding="utf-8") == "config_version: 1\n"
    assert not (tracked / "speech.local.yaml").exists()
