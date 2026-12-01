"""新号养号的小时请求预算。

背景（2026-12-01 生产实测 + `reports/tos-403-vs-callcount-2026-12-01.md`）：

- 12-01 那批号 07:20/07:30 导入，15:23（导入后 3 分钟）就开始吃生产流量，
  每号每小时 242 次、峰值 token/h 2.5M，51 分钟后整批 403 TOS；
- 同一批号**从未进入养号梯子**（`antigravity_warmup_accounts` 里一行都没有），
  而活得好的 11-20 批 16/17 个号都进过；
- 老号能以 5.6M token/h 跑十天不掉，说明上游惩罚的不是绝对量，
  而是「零龄期即满载」这个画像。

所以养号梯子除了并发/间隔，还需要一条**硬小时预算**：档位只决定并发，
真正把「头一天的总请求次数」压住的是这里的计数。

后端（`ANTIGRAVITY_WARMUP_BUDGET_BACKEND`）：

- `auto`（默认）：配了 `REDIS_URL` 就用 Redis，否则用进程内计数；
- `memory`：强制进程内；
- `redis`：强制 Redis，连不上时降级进程内并限频告警。

计数按自然小时分桶（`floor(now / 3600)`），键自带 TTL，不需要清理任务。
多副本下 Redis 提供共享额度；进程内模式只在单进程内有效（与 AGENTS.md 的
缓存约定一致，启动日志会标明后端）。
"""

from __future__ import annotations

import asyncio
import os
import time
from typing import Any, Dict, Optional

from log import log

_KEY_PREFIX = "agy:warmup:hourly"
_REDIS_ERROR_BACKOFF_SECONDS = 30.0

_lock: Optional[asyncio.Lock] = None
_memory: Dict[str, int] = {}
_memory_bucket: Optional[int] = None
_redis_client: Any = None
_redis_unavailable_until = 0.0
_backend_logged = ""


def _get_lock() -> asyncio.Lock:
    global _lock
    if _lock is None:
        _lock = asyncio.Lock()
    return _lock


def _backend_choice() -> str:
    return (os.getenv("ANTIGRAVITY_WARMUP_BUDGET_BACKEND", "auto") or "auto").strip().lower()


async def _client() -> Any:
    """按需建立 Redis 客户端；失败后 30 秒内直接走进程内。"""
    global _redis_client, _redis_unavailable_until, _backend_logged
    if _redis_client is not None:
        return _redis_client
    if time.monotonic() < _redis_unavailable_until:
        return None
    choice = _backend_choice()
    if choice == "memory":
        if _backend_logged != "memory":
            log.info("[WARMUP BUDGET] 小时预算使用进程内计数（强制 memory）")
            _backend_logged = "memory"
        return None
    try:
        from src.redis_config import create_redis_client_from_env, redis_socket_timeouts

        connect_timeout, socket_timeout = redis_socket_timeouts()
        client = create_redis_client_from_env(
            decode_responses=True,
            socket_connect_timeout=connect_timeout,
            socket_timeout=socket_timeout,
        )
        if client is None:
            if _backend_logged != "memory-auto":
                log.info("[WARMUP BUDGET] 小时预算使用进程内计数（未配置 REDIS_URL）")
                _backend_logged = "memory-auto"
            return None
        await client.ping()
        _redis_client = client
        _backend_logged = "redis"
        log.info("[WARMUP BUDGET] 小时预算使用 Redis 计数")
        return client
    except Exception as exc:  # noqa: BLE001 - 预算降级不得影响选号
        _redis_unavailable_until = time.monotonic() + _REDIS_ERROR_BACKOFF_SECONDS
        log.warning(f"[WARMUP BUDGET] Redis 不可用，降级为进程内计数: {type(exc).__name__}: {exc}")
        return None


def _reset_memory_for_tests() -> None:
    """测试钩子：清空进程内计数与 Redis 句柄。"""
    global _memory, _memory_bucket, _redis_client, _redis_unavailable_until, _backend_logged
    _memory = {}
    _memory_bucket = None
    _redis_client = None
    _redis_unavailable_until = 0.0
    _backend_logged = ""


async def reserve(
    credential_name: str,
    cap: int,
    *,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """占用一次小时预算。

    返回 ``{"allowed": bool, "used": int, "cap": int, "retry_after": float}``；
    ``cap <= 0`` 表示不限制（已过养号期或未配置）。
    """
    if not credential_name or cap <= 0:
        return {"allowed": True, "used": 0, "cap": 0, "retry_after": 0.0}

    ts = time.time() if now is None else float(now)
    bucket = int(ts // 3600)
    retry_after = max(1.0, 3600.0 - (ts - bucket * 3600.0))
    key = f"{_KEY_PREFIX}:{bucket}:{credential_name}"

    client = await _client()
    if client is not None:
        try:
            async with client.pipeline(transaction=True) as pipe:
                pipe.incr(key)
                pipe.expire(key, 3700)
                used, _ = await pipe.execute()
            used = int(used)
            return {
                "allowed": used <= cap,
                "used": used,
                "cap": int(cap),
                "retry_after": 0.0 if used <= cap else retry_after,
            }
        except Exception as exc:  # noqa: BLE001
            global _redis_unavailable_until
            _redis_unavailable_until = time.monotonic() + _REDIS_ERROR_BACKOFF_SECONDS
            log.warning(f"[WARMUP BUDGET] Redis 计数失败，本小时降级进程内: {type(exc).__name__}: {exc}")

    global _memory_bucket
    async with _get_lock():
        if _memory_bucket != bucket:
            _memory.clear()
            _memory_bucket = bucket
        used = _memory.get(credential_name, 0) + 1
        _memory[credential_name] = used
    return {
        "allowed": used <= cap,
        "used": used,
        "cap": int(cap),
        "retry_after": 0.0 if used <= cap else retry_after,
    }


__all__ = ["reserve"]
