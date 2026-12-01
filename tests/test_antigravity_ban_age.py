"""「养号后多久封号」分布：分桶边界（7 / 14 / 30 天）、养号/没养号分组与样本口径。"""

from __future__ import annotations

import aiosqlite
import pytest
import pytest_asyncio

from src.panel.warmup import (
    BAN_AGE_BUCKETS,
    _ban_age_distribution,
    bucket_ban_ages,
)
from src.storage.sqlite_manager import SQLiteManager

DAY = 86400.0


@pytest_asyncio.fixture
async def storage(tmp_path, monkeypatch):
    monkeypatch.setenv("CREDENTIALS_DIR", str(tmp_path))
    db = SQLiteManager()
    await db.initialize()
    try:
        yield db
    finally:
        await db.close()


def test_buckets_expose_7_14_30_day_boundaries():
    labels = [label for label, _low, _high in BAN_AGE_BUCKETS]
    assert labels == [
        "0–6 小时", "6–24 小时", "1–3 天",
        "3–7 天", "7–14 天", "14–30 天", "30 天以上",
    ]
    # 左闭右开且首尾相接：旧分桶「1–2 天 / 3–7 天」在 2–3 天之间会丢样本。
    for (_label, _low, high), (_next_label, low, _next_high) in zip(
        BAN_AGE_BUCKETS, BAN_AGE_BUCKETS[1:]
    ):
        assert high == low
    assert BAN_AGE_BUCKETS[0][1] == 0
    assert BAN_AGE_BUCKETS[-1][2] is None


def test_bucket_ban_ages_lands_on_each_boundary():
    ages = [0, 6 * 3600 - 1, 6 * 3600, DAY - 1, DAY, 3 * DAY, 7 * DAY, 14 * DAY, 30 * DAY, 400 * DAY]
    samples = [
        {"created_at": 1_000.0, "first_403_at": 1_000.0 + age} for age in ages
    ]
    result = bucket_ban_ages(samples)
    assert result["known"] == len(ages)
    assert [bucket["count"] for bucket in result["buckets"]] == [2, 2, 1, 1, 1, 1, 2]
    # 7 / 14 / 30 天整点各落在新区间的第一档，而不是并进「7 天以上」。
    shares = [bucket["share"] for bucket in result["buckets"]]
    assert sum(shares) == pytest.approx(1.0)


def test_bucket_ban_ages_skips_unknown_and_clamps_negative():
    result = bucket_ban_ages([
        {"created_at": 0, "first_403_at": 100.0},
        {"created_at": 100.0, "first_403_at": 0},
        {"created_at": 200.0, "first_403_at": 150.0},
    ])
    assert result["known"] == 1
    assert result["buckets"][0]["count"] == 1


def test_bucket_ban_ages_splits_warmed_and_never():
    """同一张图两组颜色：每档同时给出养过号 / 没养号的条数，并算各组中位寿命。"""
    created = 1_000.0
    samples = [
        {"created_at": created, "first_403_at": created + 8 * DAY, "warmed": True},
        {"created_at": created, "first_403_at": created + 10 * DAY, "warmed": True},
        {"created_at": created, "first_403_at": created + 2 * DAY, "warmed": False},
        {"created_at": created, "first_403_at": created + 40 * DAY, "warmed": False},
    ]
    result = bucket_ban_ages(samples)
    by_label = {bucket["label"]: bucket for bucket in result["buckets"]}
    assert by_label["7–14 天"]["warmed"] == 2
    assert by_label["7–14 天"]["never"] == 0
    assert by_label["1–3 天"]["never"] == 1
    assert by_label["30 天以上"]["never"] == 1
    assert result["known"] == 4
    assert result["groups"]["warmed"]["known"] == 2
    assert result["groups"]["warmed"]["median_seconds"] == pytest.approx(9 * DAY)
    assert result["groups"]["never"]["known"] == 2
    assert result["groups"]["never"]["median_seconds"] == pytest.approx(21 * DAY)


async def _seed(storage, name: str, *, created: float, banned_after: float | None,
                disabled: bool) -> None:
    await storage.store_credential(name, {"access_token": "t"}, mode="antigravity")
    async with aiosqlite.connect(str(storage._db_path)) as db:
        await db.execute(
            "UPDATE antigravity_credentials SET created_at = ? WHERE filename = ?",
            (created, name),
        )
        await db.commit()
    if banned_after is not None:
        await storage.update_antigravity_account_health(
            name,
            last_403_category="account_forbidden",
            last_403_at=created + banned_after,
            first_403_at=created + banned_after,
        )
    if disabled:
        await storage.update_credential_state(
            name, {"disabled": True, "error_codes": [403]}, mode="antigravity"
        )


@pytest.mark.asyncio
async def test_distribution_covers_recovered_accounts_not_only_quarantine(storage):
    """分布看账号寿命，不是看当前隔离池：复检解禁的号仍然要计入。"""
    created = 1_700_000_000.0
    await _seed(storage, "recovered.json", created=created, banned_after=8 * DAY, disabled=False)
    await _seed(storage, "tos.json", created=created, banned_after=20 * DAY, disabled=True)

    data = await storage.antigravity_ban_age_samples()
    assert len(data["samples"]) == 2
    assert data["missing"] == 0

    dist = await _ban_age_distribution(storage)
    counts = {bucket["label"]: bucket["count"] for bucket in dist["buckets"]}
    assert counts["7–14 天"] == 1
    assert counts["14–30 天"] == 1
    assert dist["known"] == 2


@pytest.mark.asyncio
async def test_distribution_splits_warmed_accounts_from_unwarmed(storage):
    """分组依据是 warmup 记录：进过梯子（哪怕中途 cancel）算养过号，其余算没养号。"""
    created = 1_700_000_000.0
    await _seed(storage, "warmed.json", created=created, banned_after=9 * DAY, disabled=True)
    await _seed(storage, "cancelled.json", created=created, banned_after=11 * DAY, disabled=True)
    await _seed(storage, "raw.json", created=created, banned_after=2 * DAY, disabled=True)

    await storage.set_antigravity_warmup(["warmed.json"], "start")
    await storage.set_antigravity_warmup(["cancelled.json"], "start")
    await storage.set_antigravity_warmup(["cancelled.json"], "cancel")
    # 「养过号」判定看是否真的走过阶梯（升过档 / 有过本档成功），不是「有没有 warmup 行」：
    # 2026-12-01 起新号导入即强制登记 L0，按后者判会让对照组消失。
    async with aiosqlite.connect(str(storage._db_path)) as db:
        await db.execute(
            "UPDATE antigravity_warmup_accounts SET level = 1, success_count = 20 "
            "WHERE credential_name IN ('warmed.json', 'cancelled.json')"
        )
        await db.commit()

    data = await storage.antigravity_ban_age_samples()
    flags = [row["warmed"] for row in data["samples"]]
    assert flags.count(True) == 2
    assert flags.count(False) == 1

    dist = await _ban_age_distribution(storage)
    assert dist["groups"]["warmed"]["known"] == 2
    assert dist["groups"]["never"]["known"] == 1
    assert dist["groups"]["warmed"]["median_seconds"] == pytest.approx(10 * DAY)
    assert dist["groups"]["never"]["median_seconds"] == pytest.approx(2 * DAY)


@pytest.mark.asyncio
async def test_distribution_reports_accounts_missing_first_403(storage):
    """历史 403 号没有首次 403 时刻时不计入分桶，但要回报缺多少，别让覆盖率失真。"""
    await _seed(storage, "legacy.json", created=1_700_000_000.0, banned_after=None, disabled=True)

    data = await storage.antigravity_ban_age_samples()
    assert data["samples"] == []
    assert data["missing"] == 1
    assert data["missing_warmed"] == 0

    dist = await _ban_age_distribution(storage)
    assert dist["known"] == 0
    assert dist["missing"] == 1


@pytest.mark.asyncio
async def test_missing_coverage_keeps_warmed_split(storage):
    """缺「首次 403」的历史号也要分养过/没养号，否则覆盖率藏在总数里。"""
    await _seed(storage, "warmed-legacy.json", created=1_700_000_000.0,
                banned_after=None, disabled=True)
    await _seed(storage, "raw-legacy.json", created=1_700_000_000.0,
                banned_after=None, disabled=True)
    await storage.set_antigravity_warmup(["warmed-legacy.json"], "start")

    async with aiosqlite.connect(str(storage._db_path)) as db:
        await db.execute(
            "UPDATE antigravity_warmup_accounts SET level = 1, success_count = 20 "
            "WHERE credential_name = 'warmed-legacy.json'"
        )
        await db.commit()

    data = await storage.antigravity_ban_age_samples()
    assert data["samples"] == []
    assert data["missing"] == 2
    assert data["missing_warmed"] == 1


@pytest.mark.asyncio
async def test_ban_age_distribution_degrades_when_backend_lacks_support():
    class Bare:
        pass

    dist = await _ban_age_distribution(Bare())
    assert dist == {
        "buckets": [],
        "known": 0,
        "missing": 0,
        "missing_warmed": 0,
        "groups": {
            "warmed": {"known": 0, "median_seconds": None},
            "never": {"known": 0, "median_seconds": None},
        },
    }
