"""新号养号：导入即强制 L0 + 小时请求预算。

对应 2026-12-01 生产事故（`reports/tos-403-vs-callcount-2026-12-01.md`）：
12-01 那批号导入 3 分钟后以 242 次/小时满载，51 分钟后整批 403 TOS，
而活下来的 11-20 批 16/17 个号都进过养号梯子。
"""

from __future__ import annotations

import time

import pytest

from src.antigravity_dynamic_warmup import (
    NEW_ACCOUNT_WARMUP_CONFIG,
    normalize_warmup_config,
    warmup_hourly_cap,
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
    assert state["config"]["hourly_cap"] == NEW_ACCOUNT_WARMUP_CONFIG["hourly_cap"]
    assert state["config"]["ramp_hours"] == NEW_ACCOUNT_WARMUP_CONFIG["ramp_hours"]
    assert state["limits"]["hourly_cap"] > 0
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


def test_hourly_cap_only_applies_inside_the_ramp_window():
    config = normalize_warmup_config({"hourly_cap": 60, "ramp_hours": 24, "max_level": 3})
    created = 1_000_000.0

    # 导入 1 小时：L0 拿满 60 次/小时。
    assert warmup_hourly_cap(config, 0, created, now=created + 3600) == 60
    # 逐档放宽，但仍在约束内。
    assert warmup_hourly_cap(config, 1, created, now=created + 3600) == 40
    assert warmup_hourly_cap(config, 2, created, now=created + 3600) == 20
    # 满档不再限流。
    assert warmup_hourly_cap(config, 3, created, now=created + 3600) == 0
    # 过了 ramp 窗口，即使还在 L0 也解除（老号不能被永久限速）。
    assert warmup_hourly_cap(config, 0, created, now=created + 25 * 3600) == 0
    # 关掉预算。
    assert warmup_hourly_cap(
        normalize_warmup_config({"hourly_cap": 0}), 0, created, now=created + 60
    ) == 0


def test_warmup_limits_expose_the_budget_knobs():
    limits = warmup_limits(normalize_warmup_config({"hourly_cap": 45, "ramp_hours": 12}), 0)
    assert limits["hourly_cap"] == 45
    assert limits["ramp_hours"] == 12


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
async def test_warmup_slot_refuses_when_hourly_budget_is_spent(tmp_path, monkeypatch):
    """预算用尽时本轮直接换号，而不是把请求打到上游。"""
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
    cap = state["limits"]["hourly_cap"]

    first = await warmup.acquire_dynamic_warmup_slot("a.json")
    assert first["acquired"] is True

    for _ in range(cap):
        await reserve("a.json", cap)

    blocked = await warmup.acquire_dynamic_warmup_slot("a.json")
    assert blocked["acquired"] is False
    assert blocked["reason"] == "hourly_cap"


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
async def test_warmup_allows_now_flags_spent_hourly_budget(tmp_path, monkeypatch):
    """换号预检必须只看不发：预算满时返回 hourly_cap，且不额外计数。"""
    monkeypatch.setenv("ANTIGRAVITY_WARMUP_BUDGET_BACKEND", "memory")
    from src import antigravity_dynamic_warmup as warmup

    manager = await _make_manager(tmp_path, monkeypatch)
    await manager.store_credential("a.json", {"access_token": "t"}, mode="antigravity")

    class _Adapter:
        _backend = manager

    monkeypatch.setattr(warmup, "get_storage_adapter", lambda: _await(_Adapter()))

    state = await manager.get_antigravity_warmup("a.json")
    cap = state["limits"]["hourly_cap"]
    assert await warmup.warmup_allows_now("a.json") == (True, "")

    for _ in range(cap):
        assert (await reserve("a.json", cap))["allowed"] is True

    assert await warmup.warmup_allows_now("a.json") == (False, "hourly_cap")
    # 预检不消耗额度。
    assert await peek("a.json", cap) == cap
