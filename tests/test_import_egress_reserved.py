"""An exhausted pool must report the real reason, not a swallowed AttributeError.

`_reserve_fixed_import_exit` asks the storage adapter how many idle nodes are
still inside a deleted account's 7-day hold whenever the free list is empty.
The adapter did not delegate that backend method, so every such import raised
AttributeError inside `_run_refresh_import` and surfaced as the generic
"导入失败" — the operator could not tell a reserved pool from a bad token.
"""
import time
from unittest.mock import AsyncMock

import pytest

from src.panel import auth as panel
from src.storage.sqlite_manager import SQLiteManager
from src.storage_adapter import StorageAdapter


def _adapter(backend):
    """Wrap the real backend in the adapter, which is what the import path sees."""
    adapter = StorageAdapter()
    adapter._backend = backend
    adapter._initialized = True
    return adapter


@pytest.fixture
async def storage(tmp_path, monkeypatch):
    from src import auth as core_auth

    monkeypatch.setenv("CREDENTIALS_DIR", str(tmp_path))
    manager = SQLiteManager()
    await manager.initialize()
    adapter = _adapter(manager)
    monkeypatch.setattr(panel, "get_storage_adapter", AsyncMock(return_value=adapter))
    monkeypatch.setattr(core_auth, "get_storage_adapter", AsyncMock(return_value=adapter))
    monkeypatch.setattr(
        panel, "get_antigravity_egress_ip_check_url", AsyncMock(return_value="https://echo.example"),
    )
    yield adapter
    await manager.close()


async def _batch_with_held_node(storage):
    group = await storage.create_proxy_group(name="PX6")
    await storage.import_proxy_group_nodes(
        group["id"], [{"name": "node", "proxy_url": "http://node.example:8080"}],
    )
    # The only idle node sits inside a deletion hold, so the free list is empty.
    await storage.reserve_antigravity_egress(
        "deleted-account.json", "node.example", expires_at=time.time() + 7 * 86400,
    )
    batch_id = await storage.refresh_import_queue.create_batch(["mock-token"], group["id"], None)
    return group["id"], batch_id


@pytest.mark.asyncio
async def test_adapter_delegates_reservation_hold_count(storage):
    """The adapter must expose the backend counter the panel import path calls."""
    group_id, _ = await _batch_with_held_node(storage)
    assert await storage.count_proxy_import_nodes_held_by_reservations(group_id) == 1


@pytest.mark.asyncio
async def test_reserved_pool_disables_with_real_reason(storage):
    _, batch_id = await _batch_with_held_node(storage)
    queue = storage.refresh_import_queue

    assert await panel.process_next_refresh_import(queue)

    item = (await queue.list_items(batch_id))[0]
    assert item["status"] == "disabled"
    assert "保留期" in (item["message"] or "")
    assert item["message"] != "导入失败"


@pytest.mark.asyncio
async def test_exhausted_pool_without_reservations_reports_no_free_node(storage, monkeypatch):
    """A pool with no idle exit must say so instead of failing blindly."""
    group = await storage.create_proxy_group(name="PX6-empty")
    await storage.import_proxy_group_nodes(
        group["id"], [{"name": "node", "proxy_url": "http://node.example:8080"}],
    )
    batch_id = await storage.refresh_import_queue.create_batch(["mock-token"], group["id"], None)
    queue = storage.refresh_import_queue
    monkeypatch.setattr(
        panel, "_reserve_fixed_import_exit", AsyncMock(return_value=(None, panel.EGRESS_NO_FREE_NODE)),
    )

    assert await panel.process_next_refresh_import(queue)

    item = (await queue.list_items(batch_id))[0]
    assert item["status"] == "disabled"
    assert "没有可用的空闲出口 IP" in (item["message"] or "")
