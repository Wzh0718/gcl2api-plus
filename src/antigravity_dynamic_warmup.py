"""Configuration and derived budgets for Antigravity dynamic warmup."""

from __future__ import annotations

import math
import time
from contextvars import ContextVar
from typing import Any, Mapping

from src.storage_adapter import get_storage_adapter
from src.stream_guard import finish_cleanup


DEFAULT_WARMUP_CONFIG: dict[str, Any] = {
    "account_initial_concurrency": 1,
    "account_target_concurrency": 0,
    "account_initial_interval_ms": 30000,
    "account_target_interval_ms": 1000,
    "observation_days": 3,
    "lease_ttl_seconds": 300,
    # Compatibility for monitoring consumers; levels no longer drive scheduling.
    "max_level": 3,
}

NEW_ACCOUNT_WARMUP_CONFIG = dict(DEFAULT_WARMUP_CONFIG)

# Cancelling warmup returns the account to ordinary routing and pacing.
_NON_SELECTABLE_STATUSES = {"paused", "account_forbidden"}


def warmup_selectable(status: str) -> bool:
    return status not in _NON_SELECTABLE_STATUSES


def normalize_warmup_config(
    config: Mapping[str, Any] | None = None,
    *,
    base: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    normalized = dict(DEFAULT_WARMUP_CONFIG)
    if base:
        normalized.update({k: v for k, v in base.items() if k in normalized})
    if config:
        normalized.update({k: v for k, v in config.items() if k in normalized})

    for scope in ("account",):
        initial_key = f"{scope}_initial_concurrency"
        target_key = f"{scope}_target_concurrency"
        initial_interval_key = f"{scope}_initial_interval_ms"
        target_interval_key = f"{scope}_target_interval_ms"
        try:
            initial = int(normalized[initial_key])
            target = int(normalized[target_key])
            initial_interval = int(normalized[initial_interval_key])
            target_interval = int(normalized[target_interval_key])
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("养号并发和间隔参数必须是整数") from exc
        for key in (initial_key, target_key, initial_interval_key, target_interval_key):
            if float(normalized[key]) != int(normalized[key]):
                raise ValueError("养号并发和间隔参数必须是整数")
        maximum_target = 64
        if not 1 <= initial <= maximum_target or not 0 <= target <= maximum_target:
            raise ValueError(f"{scope} 养号并发参数超出范围")
        if target and target < initial:
            raise ValueError(f"{scope} 目标并发不得小于初始并发")
        if not 0 <= initial_interval <= 600000 or not 0 <= target_interval <= 600000:
            raise ValueError(f"{scope} 发起间隔必须在 0-600000ms 之间")
        if target_interval > initial_interval:
            raise ValueError(f"{scope} 目标发起间隔不得大于初始间隔")
        normalized[initial_key] = initial
        normalized[target_key] = target
        normalized[initial_interval_key] = initial_interval
        normalized[target_interval_key] = target_interval

    for key, minimum, maximum in (
        ("max_level", 1, 10),
        ("lease_ttl_seconds", 30, 86400),
    ):
        try:
            value = int(normalized[key])
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"{key} 必须是整数") from exc
        if not minimum <= value <= maximum:
            raise ValueError(f"{key} 必须在 {minimum}-{maximum} 之间")
        normalized[key] = value
    try:
        days = float(normalized["observation_days"])
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("观察天数必须是数字") from exc
    if not math.isfinite(days) or not 0.01 <= days <= 365:
        raise ValueError("观察天数必须在 0.01-365 之间")
    normalized["observation_days"] = days
    return normalized


def warmup_limits(config: Mapping[str, Any], level: int = 0, *, progress: float | None = None) -> dict[str, Any]:
    max_level = int(config["max_level"])
    level = min(max(int(level), 0), max_level)
    ratio = level / max_level if progress is None else min(max(progress, 0.0), 1.0)
    from config import get_antigravity_pacing_concurrency_sync

    account_target = int(config["account_target_concurrency"])
    if account_target == 0:
        account_target = max(
            get_antigravity_pacing_concurrency_sync(),
            int(config["account_initial_concurrency"]),
        )

    def ascending(initial: int, target: int) -> int:
        return round(initial + (target - initial) * ratio)

    def descending(initial: int, target: int) -> int:
        return round(initial - (initial - target) * ratio)

    return {
        "account_concurrency": max(
            ascending(int(config["account_initial_concurrency"]), account_target), 1
        ),
        "account_interval": max(
            descending(
                int(config["account_initial_interval_ms"]),
                int(config["account_target_interval_ms"]),
            )
            / 1000,
            0,
        ),
        "max_level": max_level,
        "lease_ttl_seconds": int(config["lease_ttl_seconds"]),
        "progress": ratio,
        "observation_days": config["observation_days"],
    }


def warmup_schedule(config: Mapping[str, Any], started_at: float, status: str,
                    *, now: float | None = None) -> dict[str, Any]:
    """Wall-clock observation, independent of request counts and IP addresses."""
    stamp = time.time() if now is None else now
    duration = float(config["observation_days"]) * 86400
    elapsed = max(stamp - started_at, 0.0) if started_at else 0.0
    progress = 1.0 if status == "active" else min(elapsed / duration, 1.0)
    return {"progress": progress, "elapsed_seconds": elapsed,
            "duration_seconds": duration,
            "eta_full_at": started_at + duration if started_at else None,
            "level": int(progress * int(config["max_level"])),
            "status": "active" if status == "warming" and progress >= 1 else status}


_WARMUP_LEASE: ContextVar[str | None] = ContextVar("antigravity_warmup_lease", default=None)
_WARMUP_OUTCOME: ContextVar[str | None] = ContextVar("antigravity_warmup_outcome", default=None)


async def acquire_dynamic_warmup_slot(credential_name: str) -> dict[str, Any]:
    if not credential_name:
        return {"enabled": False, "acquired": True, "lease_id": None}
    storage = await get_storage_adapter()
    state = await storage._backend.get_antigravity_warmup(credential_name)
    status = state["status"]
    if status in {"off", "cancelled"}:
        return {"enabled": False, "acquired": True, "lease_id": None}
    if not state["selectable"]:
        return {"enabled": True, "acquired": False, "reason": status, "retry_after": 0}

    result = await storage._backend.acquire_antigravity_warmup_lease(credential_name)
    if result.get("acquired") and result.get("lease_id"):
        _WARMUP_LEASE.set(result["lease_id"])
        _WARMUP_OUTCOME.set(None)
    return result


async def warmup_allows_now(credential_name: str) -> tuple[bool, str]:
    """Read-only status/interval preflight; atomic concurrency checks stay in admission."""
    if not credential_name:
        return True, ""
    storage = await get_storage_adapter()
    state = await storage._backend.get_antigravity_warmup(credential_name)
    status = state["status"]
    if status in {"off", "cancelled"}:
        return True, ""
    if not state["selectable"]:
        return False, status
    if float(state.get("next_start_at") or 0) > time.time():
        return False, "account_interval"
    return True, ""


def note_dynamic_warmup_outcome(credential_name: str, outcome: str) -> None:
    if credential_name and _WARMUP_LEASE.get() is not None:
        _WARMUP_OUTCOME.set(outcome)


async def release_dynamic_warmup_slot(credential_name: str) -> bool:
    lease_id = _WARMUP_LEASE.get()
    outcome = _WARMUP_OUTCOME.get()
    _WARMUP_LEASE.set(None)
    _WARMUP_OUTCOME.set(None)
    if not lease_id:
        return True

    async def release():
        storage = await get_storage_adapter()
        if outcome:
            return await storage._backend.record_antigravity_warmup_result(lease_id, outcome)
        return await storage._backend.release_antigravity_warmup_lease(lease_id)

    # Clear the caller's context before protecting the asynchronous DB release.
    return await finish_cleanup(release())
