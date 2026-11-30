"""Refresh account health outside inference, with a single Redis lease holder.

The main database's check timestamps are the durable work list. Restarts and
Redis recovery reconstruct due work; no tasks can silently disappear in a queue.
Without Redis, coordination is local to this process, as logged at startup.
"""
from __future__ import annotations

import asyncio
from contextvars import Context
import hashlib
import getpass
import os
import time
import uuid
from urllib.parse import urlsplit

from log import log

_TASK = None
_WAKE = None
_LAST_SCAN = 0.0
_LAST_DISABLED_SCAN = 0.0
_POLL_SECONDS = 10
_LEASE_SECONDS = 30
_RENEW = """
if redis.call('GET', KEYS[1]) ~= ARGV[1] then return 0 end
return redis.call('EXPIRE', KEYS[1], ARGV[2])
"""
_RELEASE = """
if redis.call('GET', KEYS[1]) ~= ARGV[1] then return 0 end
return redis.call('DEL', KEYS[1])
"""


async def get_health_policy():
    from config import (get_antigravity_network_check_enabled,
                        get_antigravity_network_check_ttl_seconds,
                        get_antigravity_egress_ip_check_url)
    return (await get_antigravity_network_check_enabled(),
            await get_antigravity_network_check_ttl_seconds(),
            bool(await get_antigravity_egress_ip_check_url()))


def request_health_refresh():
    """Debounced, local notification only: never await Redis or a probe."""
    if _WAKE is not None and time.monotonic() - _LAST_SCAN >= _POLL_SECONDS:
        _WAKE.set()


async def refresh_due_accounts(manager, policy, *, before_probe=None):
    backend = manager._storage_adapter._backend
    names = await backend.health_refresh_candidates(policy)
    for name in names:
        # Re-read eligibility at execution time, including disable/pause changes
        # made while earlier accounts were waiting for the global probe limiter.
        if not await backend.health_refresh_candidates(policy, credential_name=name):
            continue
        if before_probe is not None:
            await before_probe()
        try:
            async with asyncio.timeout(90):
                await manager.check_antigravity_account_health(name)
        except Exception as exc:
            log.warning(f"[HEALTH REFRESH] credential={name} failed: {type(exc).__name__}")

    try:
        await refresh_disabled_tokens(manager)
    except Exception as exc:  # noqa: BLE001 - 刷新禁用号不得影响健康巡检
        log.warning(f"[DISABLED REFRESH] skipped: {type(exc).__name__}")


async def refresh_disabled_tokens(manager, *, limit: int = 200):
    """Keep the refresh token of recoverable disabled accounts alive.

    禁用号不参与业务轮转，所以 ``health_refresh_candidates`` 不会选中它们；
    但 400/500 这类「禁用但账号本身正常」的号重新启用时需要一份新鲜 token。
    这里只走 ``get_account_credentials`` 的同一条刷新路径（未到期则空转），
    不发业务流量、不探测上游，避免给死号额外制造请求特征。

    TOS/401 与已隔离的号由 ``disabled_token_refresh_candidates`` 排除：
    它们的 refresh token 救不回来，每次尝试只会多一条被拒记录。
    """
    global _LAST_DISABLED_SCAN
    from config import (
        get_antigravity_disabled_token_refresh_enabled,
        get_antigravity_disabled_token_refresh_interval,
    )

    if not await get_antigravity_disabled_token_refresh_enabled():
        return {"enabled": False, "checked": 0, "failed": 0}
    interval = await get_antigravity_disabled_token_refresh_interval()
    now = time.monotonic()
    if _LAST_DISABLED_SCAN and now - _LAST_DISABLED_SCAN < interval:
        return {"enabled": True, "skipped": True, "checked": 0, "failed": 0}
    _LAST_DISABLED_SCAN = now

    backend = manager._storage_adapter._backend
    names = await backend.disabled_token_refresh_candidates(limit)
    checked = 0
    failed = 0
    for name in names:
        try:
            async with asyncio.timeout(90):
                await manager.get_account_credentials(name, mode="antigravity")
            checked += 1
        except Exception as exc:  # noqa: BLE001 - 单号失败不影响其它号
            failed += 1
            log.warning(
                f"[DISABLED REFRESH] credential={name} failed: {type(exc).__name__}"
            )
    if names:
        log.info(
            f"[DISABLED REFRESH] 禁用号 token 刷新：候选 {len(names)}，成功 {checked}，失败 {failed}"
        )
    return {"enabled": True, "checked": checked, "failed": failed, "candidates": len(names)}


async def run_with_lease(client, key, owner, scan, *, heartbeat_seconds=10):
    async def heartbeat():
        while True:
            await asyncio.sleep(heartbeat_seconds)
            if not await client.eval(_RENEW, 1, key, owner, _LEASE_SECONDS):
                raise RuntimeError("health refresh lease lost")

    work = asyncio.create_task(scan(), context=Context())
    renewal = asyncio.create_task(heartbeat(), context=Context())
    try:
        done, _ = await asyncio.wait((work, renewal), return_when=asyncio.FIRST_COMPLETED)
        if renewal in done:
            await renewal
        await work
    finally:
        work.cancel()
        renewal.cancel()
        await asyncio.gather(work, renewal, return_exceptions=True)


def _lease_key(backend):
    # Distinguish independent stores sharing Redis. Password rotation must not
    # create a second leader for the same database, and secrets never enter keys.
    if getattr(backend, "main_postgres", False):
        dsn = (os.getenv("MAIN_POSTGRES_DSN") or "").strip()
    elif getattr(backend, "main_mysql", False):
        dsn = (os.getenv("MAIN_MYSQL_DSN") or "").strip()
    else:
        dsn = None
    if dsn and getattr(backend, "main_postgres", False):
        from psycopg.conninfo import conninfo_to_dict
        params = conninfo_to_dict(dsn)
        hosts = (params.get("host") or os.getenv("PGHOST", "")).split(",")
        addresses = (params.get("hostaddr") or os.getenv("PGHOSTADDR", "")).split(",")
        count = max(len(hosts), len(addresses))
        ports = (params.get("port") or os.getenv("PGPORT") or "5432").split(",")
        if len(ports) == 1:
            ports *= count
        endpoints = tuple((hosts[i] if i < len(hosts) else "",
                           addresses[i] if i < len(addresses) else "",
                           ports[i] or "5432") for i in range(count))
        database = (params.get("dbname") or os.getenv("PGDATABASE") or params.get("user")
                    or os.getenv("PGUSER") or getpass.getuser())
        identity = ("postgresql", endpoints, database,
                    os.getenv("MAIN_POSTGRES_SCHEMA", "gcli_main"),
                    params.get("service") or os.getenv("PGSERVICE", ""))
    elif dsn:
        url = urlsplit(dsn)
        identity = ("mysql", url.hostname, url.port or 3306, url.path, "")
    else:
        identity = os.path.realpath(str(backend._db_path))
    digest = hashlib.sha256(repr(identity).encode()).hexdigest()[:24]
    return f"gcli:health-refresh:v1:{digest}"


async def _refresh_once(manager, client, key):
    policy = await get_health_policy()
    if client is None:
        await refresh_due_accounts(manager, policy)
        return
    owner = uuid.uuid4().hex
    if not await client.set(key, owner, nx=True, ex=_LEASE_SECONDS):
        return
    async def fence_probe():
        if not await client.eval(_RENEW, 1, key, owner, _LEASE_SECONDS):
            raise RuntimeError("health refresh lease lost before probe")
    try:
        await run_with_lease(client, key, owner,
            lambda: refresh_due_accounts(manager, policy, before_probe=fence_probe))
    finally:
        await client.eval(_RELEASE, 1, key, owner)


async def _loop(manager, client, key):
    global _LAST_SCAN
    try:
        while True:
            _WAKE.clear()
            _LAST_SCAN = time.monotonic()
            try:
                await _refresh_once(manager, client, key)
            except Exception as exc:
                # Configured Redis unavailable: retry the distributed lease;
                # never silently start uncoordinated process-local consumers.
                log.warning(f"[HEALTH REFRESH] round postponed: {type(exc).__name__}")
            try:
                await asyncio.wait_for(_WAKE.wait(), timeout=_POLL_SECONDS)
            except TimeoutError:
                pass
    finally:
        if client is not None:
            await client.aclose()


async def start_health_refresh():
    global _TASK, _WAKE
    if _TASK is not None and not _TASK.done():
        return _TASK
    from src.credential_manager import credential_manager
    from src.redis_config import create_redis_client_from_env, redis_socket_timeouts
    manager = await credential_manager._get_or_create()
    connect, read = redis_socket_timeouts()
    client = create_redis_client_from_env(decode_responses=True,
        socket_connect_timeout=connect, socket_timeout=read)
    backend = manager._storage_adapter._backend
    _WAKE = asyncio.Event()
    log.info("[HEALTH REFRESH] backend=" + ("redis; durable work=main database" if client is not None
        else "memory (single process); restart reconstructs work from main database"))
    key = _lease_key(backend) if client is not None else None
    _TASK = asyncio.create_task(_loop(manager, client, key),
        name="antigravity_health_refresh", context=Context())
    return _TASK


async def stop_health_refresh():
    global _TASK, _WAKE
    if _TASK is not None:
        _TASK.cancel()
        await asyncio.gather(_TASK, return_exceptions=True)
    _TASK = _WAKE = None
