"""Time-driven account limits, persistence and isolation through the real store."""
import asyncio
import json

import pytest
import pytest_asyncio

from src.antigravity_dynamic_warmup import normalize_warmup_config, warmup_limits, warmup_schedule
from src.storage.sqlite_manager import SQLiteManager, sqlite_connect

DAY = 86400
START = 1800000000.0
CONFIG = {
    "observation_days": 10,
    "account_initial_concurrency": 1,
    "account_target_concurrency": 5,
    "account_initial_interval_ms": 30000,
    "account_target_interval_ms": 2000,
}


@pytest_asyncio.fixture
async def store(tmp_path, monkeypatch):
    monkeypatch.setenv("CREDENTIALS_DIR", str(tmp_path))
    monkeypatch.setattr("src.storage.antigravity_warmup_store.time.time", lambda: START)
    db = SQLiteManager()
    await db.initialize()
    for name in ("a.json", "b.json"):
        await db.store_credential(name, {"access_token": "t"}, mode="antigravity")
    await db.set_antigravity_warmup(["a.json", "b.json"], "start", CONFIG)
    yield db
    await db.close()


@pytest.mark.parametrize("days,concurrency,interval", [(-1, 1, 30), (0, 1, 30), (5, 3, 16), (10, 5, 2), (30, 5, 2)])
def test_interpolation(days, concurrency, interval):
    config = normalize_warmup_config(CONFIG)
    schedule = warmup_schedule(config, START, "warming", now=START + days * DAY)
    limits = warmup_limits(config, progress=schedule["progress"])
    assert limits["account_concurrency"] == concurrency
    assert limits["account_interval"] == interval


@pytest.mark.parametrize("days", [0, -1, 366, float('nan'), float('inf'), None, "bad"])
def test_invalid_days(days):
    with pytest.raises(ValueError):
        normalize_warmup_config({"observation_days": days})


@pytest.mark.asyncio
async def test_no_traffic_progress_and_restart_persistence(store, monkeypatch):
    monkeypatch.setattr("src.storage.antigravity_warmup_store.time.time", lambda: START + 5 * DAY)
    before = await store.get_antigravity_warmup("a.json")
    assert before["success_count"] == 0
    assert before["schedule"]["progress"] == .5
    assert before["limits"]["account_concurrency"] == 3
    assert before["limits"]["account_interval"] == 16
    assert (await store.list_antigravity_warmup())["accounts"]["a.json"]["limits"] == before["limits"]
    await store.close()
    await store.initialize()
    assert (await store.get_antigravity_warmup("a.json"))["schedule"] == before["schedule"]


@pytest.mark.asyncio
async def test_same_ip_independent_and_account_atomic(store):
    results = await asyncio.gather(*[
        store.acquire_antigravity_warmup_lease(name, "same-ip", now=START)
        for name in ("a.json", "a.json", "b.json")
    ])
    assert sum(r["acquired"] for r in results[:2]) == 1
    assert results[2]["acquired"]
    async with sqlite_connect(store._db_path) as db:
        async with db.execute("SELECT COUNT(*) FROM antigravity_warmup_ip_groups") as cursor:
            assert (await cursor.fetchone())[0] == 0


@pytest.mark.asyncio
async def test_final_interval_and_concurrency_stay_enforced(store, monkeypatch):
    now = START + 10 * DAY
    monkeypatch.setattr("src.storage.antigravity_warmup_store.time.time", lambda: now)
    assert (await store.get_antigravity_warmup("a.json"))["status"] == "active"
    for i in range(5):
        result = await store.acquire_antigravity_warmup_lease("a.json", now=now + 2 * i)
        assert result["enabled"] and result["acquired"]
        if i == 0:
            early = await store.acquire_antigravity_warmup_lease("a.json", now=now + 1)
            assert early["reason"] == "account_interval" and early["retry_after"] == 1
    blocked = await store.acquire_antigravity_warmup_lease("a.json", now=now + 10)
    assert blocked["reason"] == "account_concurrency"
    await store.set_antigravity_warmup(["a.json"], "cancel")
    assert not (await store.acquire_antigravity_warmup_lease("a.json"))["enabled"]


@pytest.mark.asyncio
async def test_success_and_rate_limit_do_not_change_clock(store, monkeypatch):
    now = START + 5 * DAY
    monkeypatch.setattr("src.storage.antigravity_warmup_store.time.time", lambda: now)
    for outcome in ("success", "rate_limited"):
        lease = await store.acquire_antigravity_warmup_lease("a.json", now=now)
        assert lease["acquired"]
        await store.record_antigravity_warmup_result(lease["lease_id"], outcome, now=now)
        assert (await store.get_antigravity_warmup("a.json"))["schedule"]["progress"] == (now - START) / (10 * DAY)
        now += 16
    assert (await store.acquire_antigravity_warmup_lease("a.json", now=now))["reason"] == "account_interval"


@pytest.mark.asyncio
async def test_pause_resume_complete_restart(store, monkeypatch):
    now = START + DAY
    monkeypatch.setattr("src.storage.antigravity_warmup_store.time.time", lambda: now)
    lease = await store.acquire_antigravity_warmup_lease("a.json")
    await store.record_antigravity_warmup_result(lease["lease_id"], "paused")
    assert not (await store.acquire_antigravity_warmup_lease("a.json"))["acquired"]
    await store.set_antigravity_warmup(["a.json"], "resume")
    assert (await store.get_antigravity_warmup("a.json"))["stage_started_at"] == START
    await store.set_antigravity_warmup(["a.json"], "complete")
    assert (await store.get_antigravity_warmup("a.json"))["limits"]["account_interval"] == 2
    await store.set_antigravity_warmup(["a.json"], "restart", CONFIG)
    state = await store.get_antigravity_warmup("a.json")
    assert state["schedule"]["progress"] == 0
    assert state["stage_started_at"] == now
    assert (await store.acquire_antigravity_warmup_lease("a.json"))["acquired"]


@pytest.mark.asyncio
async def test_legacy_config_and_ip_rows_do_not_block(store):
    async with sqlite_connect(store._db_path) as db:
        config = dict(CONFIG, ip_initial_concurrency=0, success_threshold=10000, max_level=3)
        config.pop("observation_days")
        await db.execute("UPDATE antigravity_warmup_accounts SET config_json=?, level=3", (json.dumps(config),))
        await db.execute("INSERT INTO antigravity_warmup_ip_groups (ip_key, next_start_at, config_json) VALUES (?, ?, ?)",
                         ("same-ip", START + 9999999, json.dumps(config)))
        await db.commit()
    state = await store.get_antigravity_warmup("a.json")
    assert state["config"]["observation_days"] == 3
    assert state["schedule"]["progress"] == 0
    assert (await store.acquire_antigravity_warmup_lease("a.json", "same-ip"))["acquired"]
    assert (await store.acquire_antigravity_warmup_lease("b.json", "same-ip"))["acquired"]
