"""新号自动进养号：导入即登记 L0、覆盖导入不动进度、开关可关。

养号是硬性要求，之前只能靠人工在面板点「批量开启养号」，导入路径完全没有
登记逻辑，于是新号一落库就全速进轮转。这里锁住三条行为：
1. 配置默认开启（`antigravity_warmup_auto_enroll_new_accounts`）；
2. 只有首次导入才登记养号，重复导入不重置已有进度；
3. 面板开关能关掉自动登记，关掉后新号保持 `off`。
"""

import asyncio
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import config
from src.panel import creds as creds_routes
from src.panel import warmup as warmup_routes
from src.storage.sqlite_manager import SQLiteManager


class Adapter:
    def __init__(self, manager):
        self._backend = manager

    async def get_config(self, key, default=None):
        return await self._backend.get_config(key, default)

    async def set_config(self, key, value):
        return await self._backend.set_config(key, value)


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("CREDENTIALS_DIR", str(tmp_path))
    manager = SQLiteManager()

    async def prepare():
        await manager.initialize()
        await manager.store_credential("old.json", {"access_token": "x"}, mode="antigravity")

    asyncio.run(prepare())
    adapter = Adapter(manager)

    async def get_adapter():
        return adapter

    monkeypatch.setattr(creds_routes, "get_storage_adapter", get_adapter)
    monkeypatch.setattr(warmup_routes, "get_storage_adapter", get_adapter)
    return adapter


def _patch_flag(monkeypatch, enabled: bool):
    async def flag():
        return enabled

    monkeypatch.setattr(config, "get_antigravity_warmup_auto_enroll_new_accounts", flag)
    monkeypatch.setattr(creds_routes, "get_antigravity_warmup_auto_enroll_new_accounts", flag)


def test_auto_enroll_defaults_on_and_reads_saved_value(monkeypatch):
    monkeypatch.delenv("ANTIGRAVITY_WARMUP_AUTO_ENROLL_NEW_ACCOUNTS", raising=False)
    monkeypatch.setattr(config, "_config_initialized", True)
    monkeypatch.setattr(config, "_config_cache", {})
    assert asyncio.run(config.get_antigravity_warmup_auto_enroll_new_accounts()) is True

    monkeypatch.setattr(
        config, "_config_cache", {"antigravity_warmup_auto_enroll_new_accounts": False}
    )
    assert asyncio.run(config.get_antigravity_warmup_auto_enroll_new_accounts()) is False


def test_only_new_credentials_enter_l0(store, monkeypatch):
    _patch_flag(monkeypatch, True)

    async def scenario():
        assert await creds_routes._antigravity_credential_exists("old.json") is True
        assert await creds_routes._antigravity_credential_exists("fresh.json") is False
        await store._backend.store_credential(
            "fresh.json", {"access_token": "y"}, mode="antigravity"
        )
        await creds_routes._auto_enroll_new_antigravity_account("fresh.json")
        state = await store._backend.get_antigravity_warmup("fresh.json")
        # 新号落库即 L0：并发 1 / 间隔 1.5s，等阶梯放量。
        assert state["status"] == "warming"
        assert state["level"] == 0
        assert state["limits"]["account_concurrency"] == 1
        # 已有账号不在导入路径上被动：old.json 没有养号行就是 off。
        assert (await store._backend.get_antigravity_warmup("old.json"))["status"] == "off"

    asyncio.run(scenario())


def test_disabled_switch_leaves_new_account_off(store, monkeypatch):
    _patch_flag(monkeypatch, False)

    async def scenario():
        await store._backend.store_credential(
            "manual.json", {"access_token": "z"}, mode="antigravity"
        )
        await creds_routes._auto_enroll_new_antigravity_account("manual.json")
        assert (await store._backend.get_antigravity_warmup("manual.json"))["status"] == "off"

    asyncio.run(scenario())


def test_toggle_lives_in_config_page_not_warmup_tab():
    """开关属于全局配置：桌面和移动端都放在「配置」页，养号看板里不再重复一份。"""
    root = Path(__file__).resolve().parents[1]
    front = root / "front"
    for name in ("control_panel.html", "control_panel_mobile.html"):
        html = (front / name).read_text(encoding="utf-8")
        assert html.count('id="antigravityWarmupAutoEnroll"') == 1, name
        # 必须在「配置 → 凭证与重试」面板里，而不是兼容与模型或养号看板。
        start = html.index('id="config-panel-credentials"')
        end = html.index('id="config-panel-models"')
        index = html.index('id="antigravityWarmupAutoEnroll"')
        assert start < index < end, name
        assert "warmup-auto-enroll" not in html, name

    script = (front / "common.js").read_text(encoding="utf-8")
    assert "antigravity_warmup_auto_enroll_new_accounts: getChecked('antigravityWarmupAutoEnroll')" in script
    assert "c.antigravity_warmup_auto_enroll_new_accounts !== false" in script

    routes = (root / "src/panel/config_routes.py").read_text(encoding="utf-8")
    assert 'current_config["antigravity_warmup_auto_enroll_new_accounts"]' in routes
