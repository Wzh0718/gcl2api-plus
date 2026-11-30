"""账号级封禁（TOS / account_forbidden）的隔离与出口释放。

背景（2026-11-28 复盘）：TOS 判定是账号级永久拒绝，判完之后这个号不会再产生
有效流量。但它仍绑着独占出口节点、仍被健康检查反复打，结果是

* 节点编号被死号占住（120 个节点里 50 个绑在含死号的账号上）；
* 已经被上游判定过的出口 IP，可能被下一个新号复用；
* 面板把死号算进「账号数」，容量口径失真。

本模块把「停用」升级为「隔离」：

1. 解绑出口节点（节点回池，冷却 0 秒，立即可分配）；
2. 把该出口 IP 写进 ``antigravity_egress_reservations``，默认保留 7 天；
3. 健康状态置 ``binding_status='quarantined'``，供面板与候选查询区分；
4. 保留期可被「一次性直放」口径覆盖：本次更新后的第一次 TOS 隔离不留保留期
   （``expires_at = now``，记录仍留档但不占 IP），随后自动置位，之后恢复默认。

口径边界：

* 只对 ``account_forbidden``（TOS/账号级封禁）执行隔离释放；``validation_required``
  与凭证失效不释放 IP——它们可能很快恢复，保留绑定更省事；
* 一切失败只记日志，不抛出：隔离是止损动作，不能反过来把一次可重试的请求打成失败。
"""

from __future__ import annotations

import time
from typing import Any, Dict, Optional

from log import log

REASON_TOS = "quarantine_tos"
REASON_VALIDATION = "quarantine_validation"

# 一次性直放已经用掉的标记；与 config 里的开关配合，避免每次重启都重放。
FIRST_RELEASE_FLAG = "antigravity_quarantine_first_release_direct_done"

QUARANTINE_BINDING_STATUS = "quarantined"

# 隔离释放后给节点一个短冷却：号虽然死了，但同一个出口刚被上游判过，
# 立刻分给下一个号并不划算（这是「换号不换池」的最小保护窗口）。
QUARANTINE_NODE_COOLDOWN_SECONDS = 300


# 这些分类一律把账号移出轮转（即使 auto_ban 没开）：unknown_403 在上游表现为
# 「无法归类的拒绝」，继续让它在轮转里只会反复撞同一堵墙。
ALWAYS_DISABLE_403_CATEGORIES = {"validation_required", "unknown_403"}


def should_disable_after_403(category: str, disable_account: bool = False) -> bool:
    """403 之后是否停用账号：分类表 + 分类器判定的并集。"""
    return bool(disable_account) or str(category or "") in ALWAYS_DISABLE_403_CATEGORIES


def should_release_after_403(category: str) -> bool:
    """403 是否应触发出口释放。

    地区拒绝（geo_blocked）与绑定故障（proxy_binding/proxy_drift/proxy_failed）
    的分支是「换出口重试」，释放绑定只会制造漂移；其余分类一律释放。

    与 ``NON_RELEASE_403_CATEGORIES`` 同源，单独成函数是为了让调用侧与测试
    都只依赖这一条判定。
    """
    return str(category or "") not in NON_RELEASE_403_CATEGORIES

# 这些 403 是「出口/地区」问题，由 rebind 分支处理，不做隔离释放。
NON_RELEASE_403_CATEGORIES = {
    "geo_blocked", "proxy_binding", "proxy_drift", "proxy_failed",
    "model_forbidden",
}


async def _storage():
    from src.storage_adapter import get_storage_adapter

    return await get_storage_adapter()


async def _egress_ip(storage, credential_name: str) -> str:
    """Return the last observed public exit for one account, if known."""
    try:
        health = await storage.get_antigravity_account_health(credential_name) or {}
    except Exception as exc:  # noqa: BLE001 - 读不到出口就只解绑，不阻断停用
        log.warning(f"[QUARANTINE] read health failed for {credential_name}: {exc}")
        return ""
    return str(health.get("egress_ip") or "").strip()


async def _retention_seconds(storage) -> Optional[int]:
    """Resolve the retention window, honouring the one-shot direct-release rule.

    Returns ``0`` for a direct release (IP immediately reusable), or the
    configured window. ``None`` means "no reservation row at all".
    """
    from config import (
        get_antigravity_quarantine_first_release_direct,
        get_antigravity_quarantine_retention_seconds,
    )

    try:
        if await get_antigravity_quarantine_first_release_direct():
            try:
                done = await storage.get_config(FIRST_RELEASE_FLAG, False)
            except Exception:  # noqa: BLE001 - 读不到标记就按未用掉处理
                done = False
            if not done:
                # 一次性：本次更新后的第一次 TOS 隔离直接释放。
                try:
                    await storage.set_config(FIRST_RELEASE_FLAG, True)
                except Exception as exc:  # noqa: BLE001
                    log.warning(f"[QUARANTINE] set first-release flag failed: {exc}")
                log.info("[QUARANTINE] 首次 TOS 隔离按直接释放处理（不留保留期）")
                return 0
    except Exception as exc:  # noqa: BLE001
        log.warning(f"[QUARANTINE] first-release policy read failed: {exc}")
    try:
        return int(await get_antigravity_quarantine_retention_seconds())
    except Exception:  # noqa: BLE001
        return 7 * 86400


async def release_egress(
    credential_name: str,
    *,
    reason: str = REASON_TOS,
    retention_seconds: Optional[int] = None,
    storage=None,
) -> Dict[str, Any]:
    """Detach the account's exit node and reserve (or free) its egress IP.

    ``retention_seconds=None`` resolves the policy; pass ``0`` to force a direct
    release (the backfill path for accounts suspended before this feature).
    """
    storage = storage or await _storage()
    filename = credential_name
    result: Dict[str, Any] = {
        "credential": filename,
        "egress_ip": "",
        "unbound": False,
        "retention_seconds": None,
        "reserved_until": None,
        "reason": reason,
    }

    egress_ip = await _egress_ip(storage, filename)
    result["egress_ip"] = egress_ip

    if retention_seconds is None:
        try:
            retention_seconds = await _retention_seconds(storage)
        except Exception:  # noqa: BLE001
            retention_seconds = 7 * 86400
    result["retention_seconds"] = retention_seconds

    try:
        # 统一解绑：既覆盖 group 节点，也覆盖 fixed_proxy_ip 直连模式
        # （后者 invalidate_antigravity_proxy_binding 会直接拒绝）。
        detached = await storage.detach_antigravity_egress(
            filename, cooldown_seconds=QUARANTINE_NODE_COOLDOWN_SECONDS
        )
        result["unbound"] = bool(detached.get("detached"))
        if detached.get("fixed_proxy_ip"):
            egress_ip = egress_ip or detached["fixed_proxy_ip"]
            result["egress_ip"] = egress_ip
    except Exception as exc:  # noqa: BLE001 - 解绑失败不影响停用
        log.warning(f"[QUARANTINE] unbind failed for {filename}: {exc}")

    if egress_ip:
        deadline = time.time() + max(int(retention_seconds or 0), 0)
        try:
            staged = await storage.reserve_antigravity_egress(
                filename, egress_ip, reason, expires_at=deadline
            )
            result["reserved_until"] = staged
        except Exception as exc:  # noqa: BLE001
            log.warning(f"[QUARANTINE] reserve egress failed for {filename}: {exc}")
    else:
        log.warning(f"[QUARANTINE] {filename}: 未观察到出口 IP，仅解绑节点")

    try:
        await storage.update_antigravity_account_health(
            filename, binding_status=QUARANTINE_BINDING_STATUS
        )
    except Exception as exc:  # noqa: BLE001
        log.warning(f"[QUARANTINE] mark binding_status failed for {filename}: {exc}")

    log.warning(
        f"[QUARANTINE] {filename} 已隔离：reason={reason} egress={egress_ip or '-'} "
        f"unbound={result['unbound']} retention={result['retention_seconds']}s"
    )
    return result


async def quarantine_account(
    credential_name: str,
    *,
    category: str = "account_forbidden",
    retention_seconds: Optional[int] = None,
    disable: bool = True,
) -> Dict[str, Any]:
    """Park the account (optionally) and release its exit.

    命中任何「会把账号移出轮转」的 403 都调用这里：TOS、validation_required、
    auth_invalid、unknown_403。释放出口后账号不再持有 IP，直到复检拿到 200
    才重新绑定——这正是「没 200 就不分配 IP」的执行点。
    """
    result: Dict[str, Any] = {
        "credential": credential_name,
        "category": category,
        "disabled": False,
        "released": False,
    }
    from src.credential_manager import credential_manager

    # 幂等：同一号可能被两条路径（动作表 + 403 处理器）先后调用。
    try:
        health = await (await _storage()).get_antigravity_account_health(credential_name)
    except Exception:  # noqa: BLE001
        health = {}
    already = (health or {}).get("binding_status") == QUARANTINE_BINDING_STATUS
    if already and not (health or {}).get("egress_ip"):
        result["disabled"] = bool((health or {}).get("binding_status"))
        result["released"] = {"already_quarantined": True}
        return result

    if disable:
        try:
            await credential_manager.set_cred_disabled(
                credential_name, True, mode="antigravity"
            )
            result["disabled"] = True
        except Exception as exc:  # noqa: BLE001
            log.warning(f"[QUARANTINE] disable failed for {credential_name}: {exc}")

    # 所有 403 一律释放出口（含 validation_required / auth_invalid / unknown_403）：
    # 号一旦停用或长时间停放，绑着的独占出口就是纯占用，且可能被判定过的 IP
    # 继续复用。地区拒绝与绑定漂移不走这里——它们的分支是「换出口重试」，
    # 释放反而会制造额外漂移。
    if category in NON_RELEASE_403_CATEGORIES:
        return result

    try:
        released = await release_egress(
            credential_name,
            reason=REASON_TOS if category == "account_forbidden" else REASON_VALIDATION,
            retention_seconds=retention_seconds,
        )
        result["released"] = bool(released)
        result.update({f"egress_{k}": v for k, v in released.items() if k != "credential"})
    except Exception as exc:  # noqa: BLE001
        log.warning(f"[QUARANTINE] release failed for {credential_name}: {exc}")
    return result


async def quarantine_disabled_tos_accounts(*, direct_release: bool = True) -> Dict[str, Any]:
    """Backfill: quarantine every already-disabled TOS account.

    Used once right after this release for the 2026-11-28 batch, which had been
    suspended for days by the time the feature ships, so holding their IPs for
    another seven days would only waste capacity.
    """
    storage = await _storage()
    backend = storage._backend
    rows = await backend.list_disabled_tos_credentials(limit=1000)
    released = []
    for item in rows:
        name = item.get("filename") if isinstance(item, dict) else str(item)
        if not name:
            continue
        try:
            out = await release_egress(
                name,
                reason=REASON_TOS,
                retention_seconds=0 if direct_release else None,
                storage=storage,
            )
            released.append(out)
        except Exception as exc:  # noqa: BLE001
            log.warning(f"[QUARANTINE] backfill failed for {name}: {exc}")
    summary = {
        "total": len(rows),
        "released": len([r for r in released if r.get("unbound")]),
        "direct_release": direct_release,
        "items": released,
    }
    log.warning(
        f"[QUARANTINE] backfill 完成：{summary['released']}/{summary['total']} 个 TOS 号已解绑"
        f"（direct_release={direct_release}）"
    )
    return summary


__all__ = [
    "FIRST_RELEASE_FLAG",
    "QUARANTINE_BINDING_STATUS",
    "REASON_TOS",
    "REASON_VALIDATION",
    "quarantine_account",
    "quarantine_disabled_tos_accounts",
    "release_egress",
]
