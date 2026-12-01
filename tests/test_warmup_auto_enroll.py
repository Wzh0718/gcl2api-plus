"""新号强制进养号：导入即登记 L0 + 小时硬预算，覆盖导入不动进度。

2026-12-01 生产事故：12-01 那批号导入 3 分钟后以 242 次/小时满载，51 分钟后
整批 403 TOS，且 `antigravity_warmup_accounts` 里没有它们任何一行；活下来的
11-20 批 16/17 个号都进过养号梯子。所以这里锁住四条行为：

1. 登记发生在**凭证写入路径**（`store_credential`），覆盖面板上传 / OAuth 授权 /
   导入队列，不依赖调用方记得手动登记；
2. **没有开关**：新号一律进 L0，且带 `hourly_cap` 小时预算；
3. 只有首次导入才登记，重复导入（token 刷新、覆盖上传）不重置进度；
4. 面板把这条策略写成只读说明，不再提供可关闭的复选框。
"""

import asyncio
from pathlib import Path

import pytest

import config
from src.storage.sqlite_manager import SQLiteManager


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("CREDENTIALS_DIR", str(tmp_path))
    monkeypatch.setenv("ANTIGRAVITY_WARMUP_BUDGET_BACKEND", "memory")
    manager = SQLiteManager()
    asyncio.run(manager.initialize())
    return manager


def test_new_credential_is_force_enrolled_with_hourly_budget(store):
    async def scenario():
        await store.store_credential("fresh.json", {"access_token": "y"}, mode="antigravity")
        state = await store.get_antigravity_warmup("fresh.json")
        assert state["status"] == "warming"
        assert state["level"] == 0
        assert state["limits"]["account_concurrency"] == 1
        # 起手 30s 间隔 + 60 次/小时硬预算，24 小时后自动放开。
        assert state["limits"]["account_interval"] == pytest.approx(30.0)
        assert state["limits"]["hourly_cap"] == 60
        assert state["limits"]["ramp_hours"] == 24

    asyncio.run(scenario())


def test_switch_is_gone(monkeypatch):
    """策略不可关闭：不再有 auto-enroll 开关。"""
    monkeypatch.delenv("ANTIGRAVITY_WARMUP_AUTO_ENROLL_NEW_ACCOUNTS", raising=False)
    assert not hasattr(config, "get_antigravity_warmup_auto_enroll_new_accounts")
    assert "ANTIGRAVITY_WARMUP_AUTO_ENROLL_NEW_ACCOUNTS" not in config.ENV_MAPPINGS


def test_re_import_does_not_reset_progress(store):
    async def scenario():
        await store.store_credential("old.json", {"access_token": "x"}, mode="antigravity")
        await store.set_antigravity_warmup(["old.json"], "complete")
        # 覆盖导入 / token 刷新：只更新凭证内容。
        await store.store_credential("old.json", {"access_token": "x2"}, mode="antigravity")
        assert (await store.get_antigravity_warmup("old.json"))["status"] == "active"

    asyncio.run(scenario())


def test_panel_shows_policy_readonly_without_toggle():
    """按钮没有了，说明还在：防止有人以为「关掉就没事」。"""
    root = Path(__file__).resolve().parents[1]
    front = root / "front"
    for name in ("control_panel.html", "control_panel_mobile.html"):
        html = (front / name).read_text(encoding="utf-8")
        assert "antigravityWarmupAutoEnroll" not in html, name
        assert "新账号导入后强制进入养号" in html, name

    script = (front / "common.js").read_text(encoding="utf-8")
    assert "antigravity_warmup_auto_enroll_new_accounts" not in script

    routes = (root / "src/panel/config_routes.py").read_text(encoding="utf-8")
    assert "antigravity_warmup_auto_enroll_new_accounts" not in routes
