"""Legacy budget compatibility and new-account observation defaults."""

from __future__ import annotations


import pytest

from src.antigravity_dynamic_warmup import (
    normalize_warmup_config,
    warmup_limits,
)
from src.antigravity_warmup_budget import peek, reserve
from src.storage.sqlite_manager import SQLiteManager


async def _make_manager(tmp_path, monkeypatch):
    monkeypatch.setenv("CREDENTIALS_DIR", str(tmp_path))
    # 预算必须走进程内计数：测试环境没有 Redis。
    monkeypatch.setenv("ANTIGRAVITY_WARMUP_BUDGET_BACKEND", "memory")
    manager = SQLiteManager()
    await manager.initialize()
    return manager


@pytest.mark.asyncio
async def test_new_credential_is_force_enrolled_into_warmup(tmp_path, monkeypatch):
    """导入即登记 warming L0，并把小时预算压到很低——不看任何开关。"""
    manager = await _make_manager(tmp_path, monkeypatch)

    assert await manager.store_credential("fresh.json", {"access_token": "t"}, mode="antigravity")

    state = await manager.get_antigravity_warmup("fresh.json")
    assert state["status"] == "warming"
    assert state["level"] == 0
    assert state["selectable"] is True
    assert state["config"]["observation_days"] == 3
    assert "hourly_cap" not in state["limits"]
    # 首档并发 1；发起间隔按导入配置压到 30s。
    assert state["limits"]["account_concurrency"] == 1
    assert state["limits"]["account_interval"] == pytest.approx(30.0)


@pytest.mark.asyncio
async def test_re_storing_existing_credential_does_not_reset_warmup(tmp_path, monkeypatch):
    """token 刷新会重复写同一个凭证；不能因此把养号进度打回 L0。"""
    manager = await _make_manager(tmp_path, monkeypatch)
    await manager.store_credential("a.json", {"access_token": "t1"}, mode="antigravity")
    await manager.set_antigravity_warmup(["a.json"], "complete")

    await manager.store_credential("a.json", {"access_token": "t2"}, mode="antigravity")

    state = await manager.get_antigravity_warmup("a.json")
    assert state["status"] == "active"


def test_old_budget_and_ip_config_are_ignored():
    config = normalize_warmup_config({"hourly_cap": 1, "ramp_hours": 24,
                                      "ip_initial_concurrency": "invalid"})
    assert "hourly_cap" not in config and "ip_initial_concurrency" not in config
    assert warmup_limits(config)["observation_days"] == 3


@pytest.mark.asyncio
async def test_budget_reserve_blocks_over_cap_and_resets_next_hour(monkeypatch):
    monkeypatch.setenv("ANTIGRAVITY_WARMUP_BUDGET_BACKEND", "memory")
    base = 1_800_000_000.0
    bucket_start = base - (base % 3600)

    allowed = [
        (await reserve("a.json", 3, now=bucket_start + i))["allowed"] for i in range(3)
    ]
    assert allowed == [True, True, True]

    exceeded = await reserve("a.json", 3, now=bucket_start + 10)
    assert exceeded["allowed"] is False
    # 被拒绝的尝试不消耗额度：旧实现先 INCR 再比较，会把空转次数计进预算。
    assert exceeded["used"] == 3
    assert exceeded["cap"] == 3
    assert 0 < exceeded["retry_after"] <= 3600

    # 另一个账号互不影响。
    assert (await reserve("b.json", 3, now=bucket_start + 10))["allowed"] is True

    # 进入下一小时自动归零。
    assert (await reserve("a.json", 3, now=bucket_start + 3601))["used"] == 1

    # cap=0 表示不限。
    assert (await reserve("a.json", 0, now=bucket_start + 3601))["allowed"] is True


@pytest.mark.asyncio
async def test_warmup_slot_ignores_legacy_hourly_budget(tmp_path, monkeypatch):
    """旧小时预算不再影响新的账号观察调度。"""
    monkeypatch.setenv("ANTIGRAVITY_WARMUP_BUDGET_BACKEND", "memory")
    from src import antigravity_dynamic_warmup as warmup

    manager = await _make_manager(tmp_path, monkeypatch)
    await manager.store_credential("a.json", {"access_token": "t"}, mode="antigravity")

    class _Adapter:
        _backend = manager

        async def get_credential_network(self, name, mode="antigravity"):
            return {"proxy_mode": "inherit"}

        async def get_antigravity_account_health(self, name):
            return {}

    monkeypatch.setattr(warmup, "get_storage_adapter", lambda: _await(_Adapter()))

    state = await manager.get_antigravity_warmup("a.json")
    cap = 1

    first = await warmup.acquire_dynamic_warmup_slot("a.json")
    assert first["acquired"] is True

    await warmup.release_dynamic_warmup_slot("a.json")
    await manager.set_antigravity_warmup(["a.json"], "restart", {"account_initial_interval_ms": 0, "account_target_interval_ms": 0})
    for _ in range(cap):
        await reserve("a.json", cap)

    blocked = await warmup.acquire_dynamic_warmup_slot("a.json")
    assert blocked["acquired"] is True
    await warmup.release_dynamic_warmup_slot("a.json")


async def _await(value):
    return value


@pytest.mark.asyncio
async def test_rejected_reserve_does_not_consume_budget(monkeypatch):
    """被拒绝的选号尝试不得计数；否则换号自旋会把真实用量 4 次推到 500+。"""
    monkeypatch.setenv("ANTIGRAVITY_WARMUP_BUDGET_BACKEND", "memory")
    from src import antigravity_warmup_budget as budget

    budget._reset_memory_for_tests()
    base = 1_800_000_000.0
    bucket_start = base - (base % 3600)

    for _ in range(2):
        assert (await reserve("a.json", 2, now=bucket_start + 1))["allowed"] is True

    for _ in range(20):
        blocked = await reserve("a.json", 2, now=bucket_start + 2)
        assert blocked["allowed"] is False
        assert blocked["used"] == 2

    assert await peek("a.json", 2, now=bucket_start + 3) == 2
    # 下一个小时重新开始计数。
    assert await peek("a.json", 2, now=bucket_start + 3601) == 0


@pytest.mark.asyncio
async def test_concurrent_reserve_never_exceeds_cap(monkeypatch):
    """内存后端也要保证并发下不超发。"""
    monkeypatch.setenv("ANTIGRAVITY_WARMUP_BUDGET_BACKEND", "memory")
    import asyncio

    from src import antigravity_warmup_budget as budget

    budget._reset_memory_for_tests()
    results = await asyncio.gather(
        *(reserve("a.json", 5) for _ in range(30))
    )
    assert sum(1 for item in results if item["allowed"]) == 5


@pytest.mark.asyncio
async def test_warmup_preflight_checks_interval_after_completion(tmp_path, monkeypatch):
    from src import antigravity_dynamic_warmup as warmup
    manager = await _make_manager(tmp_path, monkeypatch)
    await manager.store_credential("a.json", {"access_token": "t"}, mode="antigravity")
    await manager.set_antigravity_warmup(["a.json"], "complete")

    class Adapter:
        _backend = manager

    monkeypatch.setattr(warmup, "get_storage_adapter", lambda: _await(Adapter()))
    assert await warmup.warmup_allows_now("a.json") == (True, "")
    first = await warmup.acquire_dynamic_warmup_slot("a.json")
    assert first["acquired"]
    await warmup.release_dynamic_warmup_slot("a.json")
    assert await warmup.warmup_allows_now("a.json") == (False, "account_interval")
    await manager.set_antigravity_warmup(["a.json"], "cancel")
    assert await warmup.warmup_allows_now("a.json") == (True, "")
    await manager.close()
