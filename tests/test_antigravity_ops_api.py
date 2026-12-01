"""账号管理运维视图端点：IP 池 / 隔离池 / 时间线（只读）。"""

from __future__ import annotations

import time
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.panel.antigravity_ops import router
from src.storage.sqlite_manager import SQLiteManager
from src.utils import verify_panel_token


@pytest_asyncio.fixture
async def storage(tmp_path, monkeypatch):
    monkeypatch.setenv("CREDENTIALS_DIR", str(tmp_path))
    db = SQLiteManager()
    await db.initialize()
    try:
        yield db
    finally:
        await db.close()


@pytest_asyncio.fixture
async def client(storage, monkeypatch):
    from src.panel import antigravity_ops

    async def fake_storage():
        return storage

    monkeypatch.setattr(antigravity_ops, "get_storage_adapter", fake_storage)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[verify_panel_token] = lambda: "test-token"
    return TestClient(app)


@pytest.mark.asyncio
async def test_ip_pool_derives_five_states(client, storage):
    group = await storage.create_proxy_group(name="PX6")
    now = time.time()
    await storage.import_proxy_group_nodes(
        group["id"],
        [
            {"name": "n-bound", "proxy_url": "http://u:p@10.0.0.1:9001"},
            {"name": "n-free", "proxy_url": "http://u:p@10.0.0.2:9002"},
            {"name": "n-expired", "proxy_url": "http://u:p@10.0.0.3:9003"},
            {"name": "n-reserved", "proxy_url": "http://u:p@10.0.0.4:9004"},
        ],
    )
    await storage.store_credential("a.json", {"access_token": "t"}, mode="antigravity")

    pool = await storage.proxy_pool_overview()
    by_name = {n["name"]: n for n in pool["nodes"]}
    # 绑定一个
    node_id = by_name["n-bound"]["id"]
    async with __import__("aiosqlite").connect(str(storage._db_path)) as db:
        await db.execute(
            "UPDATE antigravity_credentials SET bound_proxy_node_id = ? WHERE filename = 'a.json'",
            (node_id,),
        )
        await db.commit()
    # 过期一个
    async with __import__("aiosqlite").connect(str(storage._db_path)) as db:
        await db.execute(
            "UPDATE proxy_group_nodes SET expires_at = ? WHERE name = 'n-expired'", (now - 60,)
        )
        await db.commit()
    # 保留一个
    await storage.reserve_antigravity_egress(
        "deleted.json", "10.0.0.4", "account_deleted", expires_at=now + 3600
    )

    resp = client.get("/antigravity/ip-pool")
    assert resp.status_code == 200
    data = resp.json()
    states = {n["name"]: n["state"] for n in data["nodes"]}
    assert states["n-bound"] == "bound"
    assert states["n-free"] == "free"
    assert states["n-expired"] == "expired"
    assert states["n-reserved"] == "reserved"
    assert data["counts"]["bound"] >= 1


@pytest.mark.asyncio
async def test_quarantine_lists_403_accounts_with_reservation(client, storage):
    await storage.store_credential("tos.json", {"access_token": "t"}, mode="antigravity")
    await storage.update_credential_state(
        "tos.json", {"disabled": True, "error_codes": [403]}, mode="antigravity"
    )
    await storage.update_antigravity_account_health(
        "tos.json", last_403_category="account_forbidden", egress_ip="10.0.0.9",
        binding_status="quarantined",
    )
    await storage.reserve_antigravity_egress(
        "tos.json", "10.0.0.9", "quarantine_tos", expires_at=time.time() + 86400
    )
    await storage.store_credential("ok.json", {"access_token": "t"}, mode="antigravity")

    # 近 7 天用量来自 billing_daily，与 call_count（轮转计数）是两回事。
    async with __import__("aiosqlite").connect(str(storage._db_path)) as db:
        await db.execute(
            "INSERT INTO billing_daily(billing_date, api_key_id, credential_name, model,"
            " currency, total_tokens, success_count, failed_count)"
            " VALUES (?, 'env', 'tos.json', 'gemini-2.5-flash-lite', 'CNY', 12345, 3, 1)",
            (datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat(),),
        )
        await db.commit()

    resp = client.get("/antigravity/quarantine")
    assert resp.status_code == 200
    data = resp.json()
    assert data["count"] == 1
    item = data["items"][0]
    assert item["credential"] == "tos.json"
    assert item["reservation"]["reason"] == "quarantine_tos"
    # 未绑定节点 + 已隔离 => 面板应判为「已释放」，即使没有保留记录
    assert item["binding_released"] is True
    assert item["stopped_at"] > 0
    assert data["by_category"]["account_forbidden"] == 1
    # 用量口径：真实聚合（success+failed），而不是被追平到池前沿的 call_count
    assert item["tokens_7d"] == 12345
    assert item["calls_7d"] == 4
    assert item["usage_days"] == 7


@pytest.mark.asyncio
async def test_timeline_merges_import_call_and_403(client, storage):
    await storage.store_credential("a.json", {"access_token": "t"}, mode="antigravity")
    await storage.update_antigravity_account_health(
        "a.json", last_403_category="account_forbidden", last_403_at=time.time()
    )
    resp = client.get("/antigravity/accounts/a.json/timeline")
    assert resp.status_code == 200
    kinds = [e["kind"] for e in resp.json()["events"]]
    assert "imported" in kinds and "403" in kinds

    assert client.get("/antigravity/accounts/../etc/passwd/timeline").status_code in (400, 404)
