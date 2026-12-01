"""Batch, explicit release of egress retention holds from the IP pool page.

Releasing is deliberately narrow: only rows still inside their hold are touched,
`expires_at = now` stops the hold while keeping the audit row, and a call with
no selector releases nothing so a UI accident cannot empty the pool's history.
"""
import time
from unittest.mock import AsyncMock

import pytest

from src.panel import antigravity_ops as ops
from src.storage.sqlite_manager import SQLiteManager
from src.storage_adapter import StorageAdapter


def _adapter(backend):
    adapter = StorageAdapter()
    adapter._backend = backend
    adapter._initialized = True
    return adapter


@pytest.fixture
async def backend(tmp_path, monkeypatch):
    monkeypatch.setenv("CREDENTIALS_DIR", str(tmp_path))
    manager = SQLiteManager()
    await manager.initialize()
    yield manager
    await manager.close()


@pytest.fixture
async def storage(backend, monkeypatch):
    adapter = _adapter(backend)
    monkeypatch.setattr(ops, "get_storage_adapter", AsyncMock(return_value=adapter))
    yield adapter


async def _holds(backend, *ips):
    now = time.time()
    for index, ip in enumerate(ips):
        await backend.reserve_antigravity_egress(
            f"deleted-{index}.json", ip, expires_at=now + 7 * 86400,
        )
    return now


def _active_ips(backend):
    """Read holds that still apply, straight from the table."""
    import sqlite3

    with sqlite3.connect(backend._db_path) as conn:
        rows = conn.execute(
            "SELECT egress_ip FROM antigravity_egress_reservations WHERE expires_at > ?",
            (time.time(),),
        ).fetchall()
    return sorted(row[0] for row in rows)


@pytest.mark.asyncio
async def test_release_specific_ips_leaves_other_holds(backend):
    await _holds(backend, "10.0.0.1", "10.0.0.2")
    released = await backend.release_antigravity_egress_reservations(egress_ips=["10.0.0.1"])
    assert [item["egress_ip"] for item in released] == ["10.0.0.1"]
    assert released[0]["previous_reason"] == "account_deleted"
    # Only the named exit stopped holding; the other row is untouched.
    assert _active_ips(backend) == ["10.0.0.2"]


@pytest.mark.asyncio
async def test_release_by_reason_only_touches_that_reason(backend):
    now = time.time()
    await backend.reserve_antigravity_egress("deleted.json", "10.0.0.3", "account_deleted", expires_at=now + 86400)
    await backend.reserve_antigravity_egress("tos.json", "10.0.0.4", "quarantine_tos", expires_at=now + 86400)
    released = await backend.release_antigravity_egress_reservations(reasons=["quarantine_tos"])
    assert [item["egress_ip"] for item in released] == ["10.0.0.4"]
    assert _active_ips(backend) == ["10.0.0.3"]


@pytest.mark.asyncio
async def test_release_all_is_complete_and_idempotent(backend):
    await _holds(backend, "10.0.0.5", "10.0.0.6")
    assert len(await backend.release_antigravity_egress_reservations(release_all=True)) == 2
    # Second call finds nothing still held, so it cannot rewrite history.
    assert await backend.release_antigravity_egress_reservations(release_all=True) == []
    assert _active_ips(backend) == []


@pytest.mark.asyncio
async def test_no_selector_releases_nothing(backend):
    await _holds(backend, "10.0.0.7")
    assert await backend.release_antigravity_egress_reservations() == []
    assert _active_ips(backend) == ["10.0.0.7"]


@pytest.mark.asyncio
async def test_released_exit_becomes_importable_again(backend):
    group = await backend.create_proxy_group(name="PX6")
    await backend.import_proxy_group_nodes(
        group["id"], [{"name": "node", "proxy_url": "http://10.0.0.8:8080"}],
    )
    await _holds(backend, "10.0.0.8")
    assert await backend.list_free_proxy_import_nodes(group["id"]) == []

    await backend.release_antigravity_egress_reservations(egress_ips=["10.0.0.8"])

    free = await backend.list_free_proxy_import_nodes(group["id"])
    assert [url for _, url in free] == ["http://10.0.0.8:8080"]


@pytest.mark.asyncio
async def test_endpoint_rejects_empty_selector_and_reports_count(storage):
    with pytest.raises(Exception) as excinfo:
        await ops.release_ip_pool_reservations(
            ops.ReleaseReservationsRequest(), _token="panel-token",
        )
    assert "请选择要释放的出口 IP 或保留原因" in str(excinfo.value)

    await _holds(storage._backend, "10.0.0.9", "10.0.0.10")
    result = await ops.release_ip_pool_reservations(
        ops.ReleaseReservationsRequest(egress_ips=["10.0.0.9"]), _token="panel-token",
    )
    assert result["released"] == 1
    assert result["items"][0]["egress_ip"] == "10.0.0.9"


@pytest.mark.asyncio
async def test_endpoint_rejects_oversized_batch(storage):
    with pytest.raises(Exception) as excinfo:
        await ops.release_ip_pool_reservations(
            ops.ReleaseReservationsRequest(
                egress_ips=[f"10.0.1.{i}" for i in range(ops.MAX_RELEASE_IPS + 1)],
            ),
            _token="panel-token",
        )
    assert "一次最多释放" in str(excinfo.value)
