"""夜间整理时刻配置化（configs/maintenance.yaml 的 maintenance.nightly_time）：
格式校验 / 装载与回落 / 配置体检 / 覆盖层写入 / 管理桥热载 / 驱动判定窗随时刻变 /
refine_status 展示值 / 设置页接口契约。"""

from __future__ import annotations

import asyncio
import asyncio as _asyncio
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from fastapi.testclient import TestClient

from src.adapters import clock as clock_unit
from src.adapters.clock import NightlyDriver
from src.adapters.clock.maintenance import (
    DEFAULT_NIGHTLY_TIME,
    MaintenanceAdminBridge,
    load_maintenance_config,
    valid_nightly_time,
    write_nightly_time,
)
from src.adapters.web import WebAdapter
from src.common import config_lifecycle, refine_status
from src.common.config_version import ConfigVersionError
from src.common.timeutil import SHANGHAI

REPO_ROOT = Path(__file__).resolve().parents[2]


def _write(path: Path, maintenance: dict | None, *, version: int | None = 1) -> None:
    doc: dict = {}
    if version is not None:
        doc["config_version"] = version
    if maintenance is not None:
        doc["maintenance"] = maintenance
    path.write_text(yaml.safe_dump(doc, allow_unicode=True), encoding="utf-8")


@pytest.mark.parametrize("value,expected", [
    ("03:33", True), ("00:00", True), ("23:59", True), ("4:00", False), ("04:60", False),
    ("24:00", False), ("03:3", False), ("", False), (333, False), (None, False), ("03:33 ", False),
])
def test_nightly_time_format(value, expected):
    assert valid_nightly_time(value) is expected


def test_default_and_shipped_file_agree(tmp_path):
    assert DEFAULT_NIGHTLY_TIME == "03:33"
    tracked, local = tmp_path / "maintenance.yaml", tmp_path / "maintenance.local.yaml"
    assert load_maintenance_config(tracked_path=tracked, local_path=local).nightly_time == "03:33"
    shipped = yaml.safe_load((REPO_ROOT / "configs" / "maintenance.yaml").read_text(encoding="utf-8"))
    assert shipped["maintenance"]["nightly_time"] == DEFAULT_NIGHTLY_TIME


def test_local_overrides_tracked_and_invalid_falls_back(tmp_path):
    tracked, local = tmp_path / "maintenance.yaml", tmp_path / "maintenance.local.yaml"
    _write(tracked, {"nightly_time": "04:10"})
    assert load_maintenance_config(tracked_path=tracked, local_path=local).nightly_time == "04:10"
    _write(local, {"nightly_time": "23:05"})
    assert load_maintenance_config(tracked_path=tracked, local_path=local).nightly_time == "23:05"
    for bad in ("25:00", "abc", 330, True, None):
        _write(local, {"nightly_time": bad})
        # 非法 → 回落出厂默认（与既有家族语义一致：非法键不回退到 tracked 的值）
        assert load_maintenance_config(tracked_path=tracked, local_path=local).nightly_time == "03:33", bad


def test_lifecycle_checks_section():
    ok = {"maintenance": {"nightly_time": "04:00"}}
    assert config_lifecycle.semantic_problems("maintenance", ok, set()) == []
    assert config_lifecycle.semantic_problems("maintenance", {}, set()) == []
    bad = {"maintenance": {"nightly_time": "4:00", "extra": 1}}
    problems = config_lifecycle.semantic_problems("maintenance", bad, set())
    assert problems == ["maintenance.nightly_time 必须是 HH:MM（24 小时制）",
                        "maintenance 含未知键 extra"]
    assert config_lifecycle.semantic_problems("maintenance", {"maintenance": "x"}, set()) == [
        "maintenance 段必须是映射"]
    # effective_document：段逐键继承
    tracked, local = Path("/nonexistent/t.yaml"), Path("/nonexistent/l.yaml")
    assert config_lifecycle.effective_document("maintenance", tracked, local) == ({}, "tracked")


def test_write_preserves_overlay_keys_and_rejects_bad_version(tmp_path):
    local = tmp_path / "maintenance.local.yaml"
    write_nightly_time(local, "05:15")  # 文件缺席：新建并补版本号
    doc = yaml.safe_load(local.read_text(encoding="utf-8"))
    assert doc == {"config_version": 1, "maintenance": {"nightly_time": "05:15"}}
    _write(local, {"nightly_time": "05:15", "other": "keep"})
    local.write_text(local.read_text(encoding="utf-8") + "unknown_key: 7\n", encoding="utf-8")
    write_nightly_time(local, "06:00")
    doc = yaml.safe_load(local.read_text(encoding="utf-8"))
    assert doc["maintenance"] == {"nightly_time": "06:00", "other": "keep"}
    assert doc["unknown_key"] == 7 and doc["config_version"] == 1
    _write(local, {"nightly_time": "05:15"}, version=99)
    with pytest.raises(ConfigVersionError):
        write_nightly_time(local, "06:00")
    assert yaml.safe_load(local.read_text(encoding="utf-8"))["maintenance"]["nightly_time"] == "05:15"
    with pytest.raises(ValueError):
        write_nightly_time(local, "4:00")


def test_bridge_view_set_and_hot_apply(tmp_path):
    tracked, local = tmp_path / "maintenance.yaml", tmp_path / "maintenance.local.yaml"
    _write(tracked, {"nightly_time": "04:00"})
    applied: list[str] = []
    bridge = MaintenanceAdminBridge(tracked_path=tracked, local_path=local,
                                    apply_hook=applied.append)
    assert bridge.view() == {"nightly_time": "04:00"}
    status, body = bridge.set_nightly_time("22:30")
    assert (status, body) == (200, {"nightly_time": "22:30", "status": "ok"})
    assert applied == ["22:30"]
    assert bridge.view() == {"nightly_time": "22:30"}
    assert yaml.safe_load(local.read_text(encoding="utf-8"))["maintenance"] == {"nightly_time": "22:30"}
    status, body = bridge.set_nightly_time("7:00")   # 非法：零落盘、不触发热载
    assert status == 400 and applied == ["22:30"]
    assert bridge.view() == {"nightly_time": "22:30"}


def _driver(tmp_path, *, nightly_time, at=(3, 33)):
    moment = {"now": datetime(2026, 12, 13, *at, tzinfo=SHANGHAI)}
    ran: list[str] = []

    class Soul:
        async def refine(self) -> int:
            ran.append("soul")
            return 1

    driver = NightlyDriver(SimpleNamespace(root=str(tmp_path)), interval=45.0,
                          now=lambda: moment["now"], soul_refiner=Soul(),
                          nightly_time=nightly_time)
    driver._write_snapshot = lambda: ran.append("snapshot")
    return driver, moment, ran


def test_nightly_window_follows_configured_time(tmp_path):
    driver, moment, ran = _driver(tmp_path, nightly_time="04:05", at=(3, 33))
    assert driver.nightly_time == "04:05"

    async def scenario():
        await driver.tick()                               # 03:33 ≠ 04:05：不触发
        assert ran == []
        moment["now"] = datetime(2026, 12, 13, 4, 5, tzinfo=SHANGHAI)
        await driver.tick()                               # 判定窗命中
        await driver.tick()                               # 同夜不重跑
        moment["now"] += timedelta(minutes=1)
        await driver.tick()
        driver.nightly_time = "23:50"                    # 当日已跑：改时刻不重跑
        moment["now"] = datetime(2026, 12, 13, 23, 50, tzinfo=SHANGHAI)
        await driver.tick()
        moment["now"] = datetime(2026, 12, 14, 23, 50, tzinfo=SHANGHAI)
        await driver.tick()                               # 次日按新时刻触发

    _asyncio.run(scenario())
    assert ran == ["soul", "snapshot", "soul", "snapshot"]
    with pytest.raises(ValueError):
        driver.nightly_time = "25:00"
    assert driver.nightly_time == "23:50"
    assert clock_unit.Clock.nightly_time.fset is not None


def test_refine_status_follows_hot_value(tmp_path):
    try:
        assert refine_status.snapshot(tmp_path)["nightly_at"] == "03:33"
        refine_status.set_nightly_at("04:20")
        assert refine_status.snapshot(tmp_path)["nightly_at"] == "04:20"
        refine_status.set_nightly_at("   ")               # 空/非字符串忽略
        assert refine_status.nightly_at() == "04:20"
    finally:
        refine_status.set_nightly_at(DEFAULT_NIGHTLY_TIME)


def _client(tmp_path, **kwargs) -> TestClient:
    return TestClient(WebAdapter(SimpleNamespace(root=tmp_path), asyncio.Queue(), **kwargs).app)


def _assert_error(response, status: int, code: str) -> dict:
    assert response.status_code == status, response.text
    body = response.json()
    assert body.get("error") == code and body.get("detail"), body
    return body


def test_routes_absent_bridge_and_contract(tmp_path):
    client = _client(tmp_path)
    _assert_error(client.get("/config/maintenance"), 503, "unavailable")
    _assert_error(client.put("/config/maintenance", json={"nightly_time": "04:00"}), 503, "unavailable")

    tracked, local = tmp_path / "maintenance.yaml", tmp_path / "maintenance.local.yaml"
    _write(tracked, {"nightly_time": "03:33"})
    applied: list[str] = []
    client = _client(tmp_path, maintenance_admin=MaintenanceAdminBridge(
        tracked_path=tracked, local_path=local, apply_hook=applied.append))
    assert client.get("/config/maintenance").json() == {"maintenance": {"nightly_time": "03:33"}}
    assert client.get("/config/maintenance").json()["maintenance"]["nightly_time"] == "03:33"
    _assert_error(client.put("/config/maintenance", json={}), 400, "invalid_parameter")
    _assert_error(client.put("/config/maintenance", json={"nightly_time": "4:00"}), 400, "invalid_parameter")
    assert applied == [] and not local.exists()           # 非法请求零落盘

    response = client.put("/config/maintenance", json={"nightly_time": "04:30"})
    assert response.status_code == 200, response.text
    assert response.json() == {"nightly_time": "04:30", "status": "ok"}
    assert applied == ["04:30"]
    assert client.get("/config/maintenance").json()["maintenance"]["nightly_time"] == "04:30"
    assert yaml.safe_load(local.read_text(encoding="utf-8"))["maintenance"] == {"nightly_time": "04:30"}


def test_route_write_failure_is_503_without_apply(tmp_path):
    local = tmp_path / "maintenance.local.yaml"
    local.mkdir()                                        # 目标是目录：落盘必然失败
    applied: list[str] = []
    client = _client(tmp_path, maintenance_admin=MaintenanceAdminBridge(
        tracked_path=tmp_path / "maintenance.yaml", local_path=local, apply_hook=applied.append))
    body = _assert_error(client.put("/config/maintenance", json={"nightly_time": "04:00"}),
                         503, "storage_failed")
    assert "权限" in body["detail"] or "保存" in body["detail"]
    assert applied == []
