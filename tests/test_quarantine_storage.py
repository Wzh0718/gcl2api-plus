"""隔离相关存储：保留期原因、直接释放、禁用号 token 刷新候选。"""

from __future__ import annotations

import time

import pytest
import pytest_asyncio

from src.storage.sqlite_manager import SQLiteManager


@pytest_asyncio.fixture
async def storage(tmp_path, monkeypatch):
    monkeypatch.setenv("CREDENTIALS_DIR", str(tmp_path))
    db = SQLiteManager()
    await db.initialize()
    try:
        yield db
    finally:
        await db.close()


async def _make(storage, name, *, disabled, codes, category=None):
    await storage.store_credential(name, {"access_token": "t"}, mode="antigravity")
    if disabled:
        await storage.update_credential_state(
            name, {"disabled": True, "error_codes": codes}, mode="antigravity"
        )
    if category:
        await storage.update_antigravity_account_health(
            name, last_403_category=category
        )


@pytest.mark.asyncio
async def test_disabled_token_refresh_candidates_skip_tos_and_quarantine(storage):
    await _make(storage, "five-hundred.json", disabled=True, codes=[500])
    await _make(storage, "plain.json", disabled=True, codes=[])
    await _make(storage, "tos.json", disabled=True, codes=[403], category="account_forbidden")
    await _make(storage, "validation.json", disabled=True, codes=[403], category="validation_required")
    await _make(storage, "alive.json", disabled=False, codes=[])

    names = await storage.disabled_token_refresh_candidates()
    assert "five-hundred.json" in names
    assert "plain.json" in names
    assert "tos.json" not in names, "TOS 号刷新 token 救不回来，不应进入候选"
    assert "validation.json" not in names
    assert "alive.json" not in names, "启用号走正常刷新路径，不在此列"


@pytest.mark.asyncio
async def test_list_disabled_tos_credentials(storage):
    await _make(storage, "tos.json", disabled=True, codes=[403], category="account_forbidden")
    await _make(storage, "five-hundred.json", disabled=True, codes=[500])
    rows = await storage.list_disabled_tos_credentials()
    names = {row["filename"] for row in rows}
    assert names == {"tos.json"}


@pytest.mark.asyncio
async def test_direct_release_keeps_audit_row_but_frees_ip(storage):
    now = time.time()
    await storage.reserve_antigravity_egress(
        "tos.json", "138.59.205.6", "quarantine_tos", expires_at=now
    )
    # 记录还在，用于追溯；但已过期，不再占用出口。
    assert not await storage.is_antigravity_egress_ip_in_use("other.json", "138.59.205.6")

    await storage.reserve_antigravity_egress(
        "tos2.json", "138.59.204.214", "quarantine_tos", expires_at=now + 3600
    )
    assert await storage.is_antigravity_egress_ip_in_use("other.json", "138.59.204.214")


@pytest.mark.asyncio
async def test_detach_covers_fixed_proxy_ip_accounts(storage):
    """fixed_proxy_ip 直连模式的号，旧解绑接口会拒绝，必须走 detach。"""
    await storage.store_credential("pin.json", {"access_token": "t"}, mode="antigravity")
    await storage.create_proxy_group(name="PX6")
    group = (await storage.list_proxy_groups())[0]
    await storage.import_proxy_group_nodes(
        group["id"], [{"name": "n1", "proxy_url": "http://u:p@10.9.9.9:9000"}]
    )
    async with __import__("aiosqlite").connect(str(storage._db_path)) as db:
        node = await (await db.execute("SELECT id FROM proxy_group_nodes LIMIT 1")).fetchone()
        await db.execute(
            "UPDATE antigravity_credentials SET bound_proxy_node_id=?, fixed_proxy_ip='10.9.9.9' "
            "WHERE filename='pin.json'",
            (node[0],),
        )
        await db.commit()

    assert not await storage.invalidate_antigravity_proxy_binding("pin.json", cooldown_seconds=0)
    out = await storage.detach_antigravity_egress("pin.json", cooldown_seconds=300)
    assert out["detached"] is True
    assert out["fixed_proxy_ip"] == "10.9.9.9"
    async with __import__("aiosqlite").connect(str(storage._db_path)) as db:
        row = await (await db.execute(
            "SELECT bound_proxy_node_id, fixed_proxy_ip FROM antigravity_credentials WHERE filename='pin.json'"
        )).fetchone()
        cool = await (await db.execute(
            "SELECT cooldown_until FROM proxy_group_nodes WHERE id=?", (node[0],)
        )).fetchone()
    assert row == (None, None)
    assert cool[0] > 0


@pytest.mark.asyncio
async def test_first_403_is_written_once(storage):
    """last_403_at 每轮刷新都会覆盖，first_403_at 必须保留最早一次。"""
    await storage.store_credential("a.json", {"access_token": "t"}, mode="antigravity")
    await storage.update_antigravity_account_health(
        "a.json", last_403_at=100.0, first_403_at=100.0, last_403_category="account_forbidden"
    )
    await storage.update_antigravity_account_health(
        "a.json", last_403_at=900.0, last_403_category="account_forbidden"
    )
    health = await storage.get_antigravity_account_health("a.json")
    assert health["last_403_at"] == 900.0
    assert health["first_403_at"] == 100.0
