"""Configuration and derived budgets for Antigravity dynamic warmup."""

from __future__ import annotations

import hashlib
import time
from contextvars import ContextVar
from typing import Any, Mapping, Optional

from src.storage_adapter import get_storage_adapter
from src.stream_guard import finish_cleanup
from log import log


DEFAULT_WARMUP_CONFIG: dict[str, Any] = {
    "account_initial_concurrency": 1,
    "account_target_concurrency": 0,
    "account_initial_interval_ms": 1500,
    # 满档间隔必须不低于 pacing 的平均间隔（uniform(0,2s) 均值 1s）。
    # 旧默认 80ms 会在 L3 被 pacing 完全掩盖：养号完成后等于取消限速，
    # 只剩 pacing 那一层随机间隔，与养号「逐步推进到可控节奏」的目的相反。
    "account_target_interval_ms": 1000,
    "ip_initial_concurrency": 1,
    "ip_target_concurrency": 1,
    "ip_initial_interval_ms": 1500,
    "ip_target_interval_ms": 1000,
    "success_threshold": 10,
    "window_seconds": 1800,
    "max_level": 3,
    "lease_ttl_seconds": 300,
    # 新号硬小时预算：只压「头 ramp_hours 小时内每小时的请求次数」，
    # 与档位并发互补。0 表示不限。见 reports/tos-403-vs-callcount-2026-12-01.md：
    # 12-01 那批号零养号 242 次/小时、3 分钟开跑，51 分钟整批 TOS。
    "hourly_cap": 60,
    "ramp_hours": 24,
}

# 新导入账号强制走的养号配置（不受面板默认值影响，强制打开）。
NEW_ACCOUNT_WARMUP_CONFIG: dict[str, Any] = {
    "account_initial_concurrency": 1,
    "account_target_concurrency": 0,
    "account_initial_interval_ms": 30000,
    "account_target_interval_ms": 1000,
    "ip_initial_concurrency": 1,
    "ip_target_concurrency": 1,
    "ip_initial_interval_ms": 30000,
    "ip_target_interval_ms": 1000,
    "success_threshold": 10,
    "window_seconds": 1800,
    "max_level": 3,
    "lease_ttl_seconds": 300,
    "hourly_cap": 60,
    "ramp_hours": 24,
}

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
        normalized.update(base)
    if config:
        normalized.update(config)

    for scope in ("account", "ip"):
        initial_key = f"{scope}_initial_concurrency"
        target_key = f"{scope}_target_concurrency"
        initial_interval_key = f"{scope}_initial_interval_ms"
        target_interval_key = f"{scope}_target_interval_ms"
        try:
            initial = int(normalized[initial_key])
            target = int(normalized[target_key])
            initial_interval = int(normalized[initial_interval_key])
            target_interval = int(normalized[target_interval_key])
        except (TypeError, ValueError) as exc:
            raise ValueError("养号并发和间隔参数必须是整数") from exc
        maximum_target = 64 if scope == "account" else 10000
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
        ("success_threshold", 1, 10000),
        ("window_seconds", 0, 604800),
        ("max_level", 1, 10),
        ("lease_ttl_seconds", 30, 86400),
        # 0 = 不限；上限按「一小时一万次」兜底，避免误配成天文数字后失去意义。
        ("hourly_cap", 0, 10000),
        ("ramp_hours", 0, 720),
    ):
        try:
            value = int(normalized[key])
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{key} 必须是整数") from exc
        if not minimum <= value <= maximum:
            raise ValueError(f"{key} 必须在 {minimum}-{maximum} 之间")
        normalized[key] = value
    return normalized


def warmup_limits(config: Mapping[str, Any], level: int) -> dict[str, Any]:
    max_level = int(config["max_level"])
    level = min(max(int(level), 0), max_level)
    ratio = level / max_level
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
        "ip_concurrency": max(
            ascending(
                int(config["ip_initial_concurrency"]),
                int(config["ip_target_concurrency"]),
            ),
            1,
        ),
        "ip_interval": max(
            descending(
                int(config["ip_initial_interval_ms"]),
                int(config["ip_target_interval_ms"]),
            )
            / 1000,
            0,
        ),
        "success_threshold": int(config["success_threshold"]),
        "window_seconds": int(config["window_seconds"]),
        "max_level": max_level,
        "lease_ttl_seconds": int(config["lease_ttl_seconds"]),
        "hourly_cap": int(config["hourly_cap"]),
        "ramp_hours": int(config["ramp_hours"]),
    }


def warmup_hourly_cap(
    config: Mapping[str, Any],
    level: int,
    created_at: float,
    *,
    now: Optional[float] = None,
) -> int:
    """当前这一小时允许的上游请求次数；0 表示不限。

    只压「账号导入后的 ramp_hours 小时」，到点自动解除——不依赖档位是否升满，
    否则被 5xx 打回 level 0 的老号会被永久限速。档位越低越严：0 档取
    ``hourly_cap =<< 满档时为 0（不限）``，按 level/max_level 线性放到不限。
    """
    cap = int(config.get("hourly_cap") or 0)
    ramp_hours = int(config.get("ramp_hours") or 0)
    if cap <= 0 or ramp_hours <= 0:
        return 0
    stamp = time.time() if now is None else float(now)
    if not created_at or stamp - float(created_at) >= ramp_hours * 3600:
        return 0
    max_level = max(int(config.get("max_level") or 1), 1)
    level = min(max(int(level), 0), max_level)
    if level >= max_level:
        return 0
    # 0 档 = cap；逐档放宽，最后一档之前仍保留至少 1/4 cap 的约束。
    remaining = max_level - level
    return max(int(round(cap * remaining / max_level)), 1)


def warmup_ip_key(network: Mapping[str, Any], health: Mapping[str, Any]) -> str:
    egress_ip = str(health.get("egress_ip") or "").strip()
    if egress_ip:
        return f"ip:{egress_ip}"
    node_id = network.get("bound_proxy_node_id")
    if node_id:
        return f"node:{int(node_id)}"
    proxy_url = str(network.get("bound_proxy_url") or network.get("proxy_url") or "")
    if proxy_url:
        digest = hashlib.sha256(proxy_url.encode("utf-8")).hexdigest()[:24]
        return f"proxy:{digest}"
    mode = str(network.get("proxy_mode") or "inherit")
    return f"mode:{mode}"


_WARMUP_LEASE: ContextVar[str | None] = ContextVar("antigravity_warmup_lease", default=None)
_WARMUP_OUTCOME: ContextVar[str | None] = ContextVar("antigravity_warmup_outcome", default=None)


async def acquire_dynamic_warmup_slot(credential_name: str) -> dict[str, Any]:
    if not credential_name:
        return {"enabled": False, "acquired": True, "lease_id": None}
    storage = await get_storage_adapter()
    state = await storage._backend.get_antigravity_warmup(credential_name)
    status = state["status"]
    if status in {"off", "active", "cancelled"}:
        return {"enabled": False, "acquired": True, "lease_id": None}
    if not state["selectable"]:
        return {"enabled": True, "acquired": False, "reason": status, "retry_after": 0}

    # 硬小时预算先于租约：超标时直接让本轮换号，不占用该号的并发租约。
    limits = state.get("limits") or {}
    cap = warmup_hourly_cap(
        limits,
        int(state.get("level") or 0),
        float(state.get("created_at") or 0),
    )
    if cap > 0:
        from src.antigravity_warmup_budget import reserve

        budget = await reserve(credential_name, cap)
        if not budget.get("allowed"):
            log.info(
                f"[WARMUP] {credential_name} 本小时已用 {budget['used']}/{cap} 次，"
                f"本轮跳过（{budget['retry_after']:.0f}s 后重置）"
            )
            return {
                "enabled": True,
                "acquired": False,
                "reason": "hourly_cap",
                "retry_after": budget.get("retry_after", 0.0),
                "used": budget.get("used", 0),
                "cap": cap,
            }

    network = await storage.get_credential_network(credential_name, mode="antigravity")
    health = await storage.get_antigravity_account_health(credential_name)
    result = await storage._backend.acquire_antigravity_warmup_lease(
        credential_name, warmup_ip_key(network, health)
    )
    if result.get("acquired") and result.get("lease_id"):
        _WARMUP_LEASE.set(result["lease_id"])
        _WARMUP_OUTCOME.set(None)
    return result


async def warmup_allows_now(credential_name: str) -> tuple[bool, str]:
    """只读预检：该账号此刻能否再发一次上游请求。

    与 ``acquire_dynamic_warmup_slot`` 的判断顺序一致（状态 → 可选性 →
    小时预算），但不占租约、不消耗预算。换号阶段先用它过滤候选，避免
    选中一个注定在准入处被拒的 warming 账号。

    Returns:
        ``(allowed, reason)``；不可用时 reason 为 ``hourly_cap`` 或养号状态。
    """
    if not credential_name:
        return True, ""
    storage = await get_storage_adapter()
    state = await storage._backend.get_antigravity_warmup(credential_name)
    status = state["status"]
    if status in {"off", "active", "cancelled"}:
        return True, ""
    if not state["selectable"]:
        return False, status
    limits = state.get("limits") or {}
    cap = warmup_hourly_cap(
        limits,
        int(state.get("level") or 0),
        float(state.get("created_at") or 0),
    )
    if cap > 0:
        from src.antigravity_warmup_budget import peek

        used = await peek(credential_name, cap)
        if used >= cap:
            return False, "hourly_cap"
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
