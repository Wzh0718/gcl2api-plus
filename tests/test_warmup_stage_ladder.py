"""养号阶梯：驻留时长 × 本档成功 双门控。

旧实现只看「30 分钟窗口内成功 10 次」，30 分钟就能从 L0 跳到满档；
新实现每档必须坐满 stage_hours 且达到 min_success 才升一档。
"""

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


async def _start(storage, name="a.json"):
    await storage.store_credential(name, {"access_token": "t"}, mode="antigravity")
    await storage.set_antigravity_warmup(
        [name], "start", {"max_level": 3, "success_threshold": 1}
    )
    return await storage.get_antigravity_warmup(name)


async def _hit(storage, name, times):
    for _ in range(times):
        lease = await storage.acquire_antigravity_warmup_lease(name, "ip-1")
        if not lease.get("lease_id"):
            return
        await storage.record_antigravity_warmup_result(lease["lease_id"], "success")


@pytest.mark.asyncio
async def test_no_advance_without_dwell_time(storage, monkeypatch):
    async def hours():
        return [24.0, 24.0, 24.0, 24.0]

    async def mins():
        return [1, 1, 1, 1]

    monkeypatch.setattr("config.get_antigravity_warmup_stage_hours", hours)
    monkeypatch.setattr("config.get_antigravity_warmup_min_success", mins)

    state = await _start(storage)
    assert state["status"] == "warming"
    await _hit(storage, "a.json", 5)
    state = await storage.get_antigravity_warmup("a.json")
    assert state["level"] == 0, "没坐满 24h 不允许升档，成功次数再多也不行"


@pytest.mark.asyncio
async def test_advance_when_dwell_and_quota_both_met(storage, monkeypatch):
    async def hours():
        return [0.0, 0.0, 0.0, 0.0]

    async def mins():
        return [1, 1, 1, 1]

    monkeypatch.setattr("config.get_antigravity_warmup_stage_hours", hours)
    monkeypatch.setattr("config.get_antigravity_warmup_min_success", mins)

    await _start(storage)
    await _hit(storage, "a.json", 1)
    state = await storage.get_antigravity_warmup("a.json")
    assert state["level"] == 1, "驻留与配额都满足时应升一档"


@pytest.mark.asyncio
async def test_stage_targets_fall_back_to_last_step(storage):
    async def hours():
        return [24.0, 24.0]

    async def mins():
        return [20, 40]

    monkeypatch = pytest.MonkeyPatch()

    async def _hours():
        return [24.0, 24.0]

    async def _mins():
        return [20, 40]

    import config

    monkeypatch.setattr(config, "get_antigravity_warmup_stage_hours", _hours)
    monkeypatch.setattr(config, "get_antigravity_warmup_min_success", _mins)
    try:
        assert await warmup_store._stage_targets(0, 3) == (24.0, 20)
        assert await warmup_store._stage_targets(5, 3) == (24.0, 40)
    finally:
        monkeypatch.undo()
    void = (hours, mins)
    assert void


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
