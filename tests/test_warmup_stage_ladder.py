"""Health refresh regression formerly covered alongside the warmup ladder."""

from __future__ import annotations

import pytest
import pytest_asyncio

from src.storage.sqlite_manager import SQLiteManager
from src.storage import antigravity_warmup_store as warmup_store


@pytest_asyncio.fixture
async def storage(tmp_path, monkeypatch):
    monkeypatch.setenv("CREDENTIALS_DIR", str(tmp_path))
    db = SQLiteManager()
    await db.initialize()
    try:
        yield db
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_disabled_refresh_runs_once_then_throttles(monkeypatch):
    """回归：_LAST_DISABLED_SCAN 曾在模块级未初始化，生产上每轮 NameError。"""
    import config
    import src.antigravity_health_refresh as health_refresh

    calls = {"n": 0}

    class _Backend:
        async def disabled_token_refresh_candidates(self, limit=200):
            calls["n"] += 1
            return []

    class _Adapter:
        _backend = _Backend()

    class _Manager:
        _storage_adapter = _Adapter()

    async def _enabled():
        return True

    async def _interval():
        return 21600

    monkeypatch.setattr(config, "get_antigravity_disabled_token_refresh_enabled", _enabled)
    monkeypatch.setattr(config, "get_antigravity_disabled_token_refresh_interval", _interval)
    monkeypatch.setattr(health_refresh, "_LAST_DISABLED_SCAN", 0.0)

    first = await health_refresh.refresh_disabled_tokens(_Manager())
    second = await health_refresh.refresh_disabled_tokens(_Manager())
    assert first["candidates"] == 0 and "skipped" not in first
    assert second.get("skipped") is True, "同一轮内第二次调用应被节流"
    assert calls["n"] == 1
    assert health_refresh._LAST_DISABLED_SCAN > 0
