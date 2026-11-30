"""备选账号缺少 project_id 时的运行时补齐。

背景（2026-11-30 排查）：`project_id` 不是请求时算出来的，它在 OAuth 授权那一刻
就写进凭证 JSON（`src/auth.py::_prepare_credentials_data`），之后只有面板
「检验/重新获取项目」会更新它。请求热路径上 `apply_cred_result` 只读
`credential_data["project_id"]`，读到空就直接 `return False` —— 表现为监控面板
上「备选账号 未发送」，随后把原账号的上游 503 原样透传给客户端。

更糟的是授权流程拿不到项目时会把 `DEFAULT_PROJECT_ID`（写死的
`gemini-pro-1751713012-07fc4dfd`）写进凭证：它不属于该账号，请求必然被上游
拒绝，但凭证本身看起来「有 project_id」。

这里补上缺的一步：请求路径发现 project_id 为空时，用该账号自己的 token 走一次
`loadCodeAssist → onboardUser`（复用 `fetch_project_id_and_tier`，与面板检验
同一条链路），拿到项目后 CAS 写回凭证，再继续发送。

约束：
- 只在 project_id 为空时触发；有值绝不改写（避免覆盖面板/登录写入的结论）。
- 进程内按凭证去重（同一账号并发只补一次）+ 负缓存（默认 300 秒），
  防止坏号把 `onboardUser` 打成风暴。
- 失败只记日志，不写冷却、不禁用账号：补齐是本地基础设施动作，不代表
  上游对账号的结论。
"""

from __future__ import annotations

import asyncio
import os
import time
from typing import Any, Dict, Mapping, Optional

from log import log

# 必须与 src/auth.py 的 DEFAULT_PROJECT_ID 保持一致：那是授权流程拿不到项目时
# 写死的兜底值，不属于任何新账号。测试里有一致性断言。
DEFAULT_PROJECT_ID = "gemini-pro-1751713012-07fc4dfd"

# 凭证名 → 失败时刻（monotonic）。窗口内不再重试补齐。
_NEGATIVE: Dict[str, float] = {}
# 凭证名 → 锁，保证同一账号并发请求只打一次上游。
_LOCKS: Dict[str, asyncio.Lock] = {}
_DEFAULT_COOLDOWN_SECONDS = 300.0
# 补齐调用是请求热路径上的「尽力而为」，超时比上游 30s 更短，避免换号被拖住。
_DEFAULT_TIMEOUT_SECONDS = 8.0


def _is_hardcoded_default(credential_data: Mapping[str, Any]) -> bool:
    """判断 project_id 是否为授权流程写死的兜底项目（它不属于该账号）。"""
    if str(credential_data.get("project_source") or "") == "default":
        return True
    return str(credential_data.get("project_id") or "").strip() == DEFAULT_PROJECT_ID


def _enabled() -> bool:
    raw = os.getenv("ANTIGRAVITY_PROJECT_BACKFILL_ENABLED", "1").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def _cooldown_seconds() -> float:
    raw = os.getenv("ANTIGRAVITY_PROJECT_BACKFILL_COOLDOWN_SECONDS", "").strip()
    if not raw:
        return _DEFAULT_COOLDOWN_SECONDS
    try:
        value = float(raw)
    except ValueError:
        return _DEFAULT_COOLDOWN_SECONDS
    return value if value > 0 else _DEFAULT_COOLDOWN_SECONDS


def _timeout_seconds() -> float:
    """补齐调用在请求热路径上执行，必须比上游 30s 默认超时短。"""
    raw = os.getenv("ANTIGRAVITY_PROJECT_BACKFILL_TIMEOUT_SECONDS", "").strip()
    if not raw:
        return _DEFAULT_TIMEOUT_SECONDS
    try:
        value = float(raw)
    except ValueError:
        return _DEFAULT_TIMEOUT_SECONDS
    return value if value > 0 else _DEFAULT_TIMEOUT_SECONDS


def _lock_for(credential_name: str) -> asyncio.Lock:
    lock = _LOCKS.get(credential_name)
    if lock is None:
        lock = asyncio.Lock()
        _LOCKS[credential_name] = lock
    return lock


def reset_backfill_state() -> None:
    """清空负缓存与锁（测试与配置变更后使用）。"""
    _NEGATIVE.clear()
    _LOCKS.clear()


async def _fetch_project_id(
    credential_name: str, credential_data: Mapping[str, Any]
) -> Optional[str]:
    from config import get_antigravity_api_url
    from src.google_oauth_api import ProjectEligibilityError, fetch_project_id_and_tier
    from src.utils import get_antigravity_user_agent_for

    access_token = credential_data.get("access_token") or credential_data.get("token")
    if not access_token:
        return None

    api_base_url = await get_antigravity_api_url()
    user_agent = get_antigravity_user_agent_for(dict(credential_data), credential_name)
    proxy_url = credential_data.get("proxy_url") or None
    proxy_mode = credential_data.get("proxy_mode", "inherit") or "inherit"
    if proxy_mode == "direct":
        proxy_url = None
    elif proxy_mode == "inherit":
        proxy_url = ...

    try:
        project_id, _tier = await fetch_project_id_and_tier(
            access_token=access_token,
            user_agent=user_agent,
            api_base_url=api_base_url,
            proxy_url=proxy_url,
        )
    except ProjectEligibilityError as exc:
        log.warning(
            f"[PROJECT BACKFILL] {credential_name} 补齐被上游拒绝: {exc}"
        )
        return None
    except Exception as exc:  # noqa: BLE001 - 补齐失败不影响主流程
        log.warning(
            f"[PROJECT BACKFILL] {credential_name} 补齐调用失败: "
            f"{type(exc).__name__}: {exc}"
        )
        return None

    project_id = (project_id or "").strip()
    return project_id or None


async def _persist_project_id(
    credential_name: str, credential_data: Mapping[str, Any], project_id: str
) -> None:
    from src.storage_adapter import get_storage_adapter

    expected = dict(credential_data)
    replacement = dict(credential_data, project_id=project_id)
    try:
        storage = await get_storage_adapter()
        await storage.compare_and_swap_credential(
            credential_name, expected, replacement, mode="antigravity"
        )
    except Exception as exc:  # noqa: BLE001 - 落库失败只记录，内存里仍可用
        log.warning(
            f"[PROJECT BACKFILL] {credential_name} 写回 project_id 失败: "
            f"{type(exc).__name__}: {exc}"
        )


async def resolve_project_id(
    credential_name: str, credential_data: Dict[str, Any]
) -> str:
    """返回可用的 project_id；缺失时尝试向上下游补齐并写回凭证。

    Args:
        credential_name: 凭证文件名（日志与去重键，不含敏感信息）。
        credential_data: 凭证数据；补齐成功后就地写入 ``project_id``。

    Returns:
        可用的 project_id，补齐失败时返回空串。
    """
    existing = str(credential_data.get("project_id") or "").strip()
    if existing and not _is_hardcoded_default(credential_data):
        return existing
    if not _enabled():
        log.warning(
            f"[PROJECT BACKFILL] {credential_name} 缺少 project_id，"
            "但补齐已由 ANTIGRAVITY_PROJECT_BACKFILL_ENABLED=0 关闭"
        )
        return ""

    async with _lock_for(credential_name):
        # 等锁期间可能已被同账号的其它请求补齐。
        existing = str(credential_data.get("project_id") or "").strip()
        if existing and not _is_hardcoded_default(credential_data):
            return existing
        failed_at = _NEGATIVE.get(credential_name)
        if failed_at is not None and time.monotonic() - failed_at < _cooldown_seconds():
            log.info(
                f"[PROJECT BACKFILL] {credential_name} 仍在补齐负缓存窗口内，跳过"
            )
            return ""

        log.warning(
            f"[PROJECT BACKFILL] {credential_name} 缺少 project_id，"
            "按 loadCodeAssist → onboardUser 补齐"
        )
        try:
            async with asyncio.timeout(_timeout_seconds()):
                project_id = await _fetch_project_id(credential_name, credential_data)
        except (TimeoutError, asyncio.TimeoutError):
            log.warning(
                f"[PROJECT BACKFILL] {credential_name} 补齐超时"
                f"（>{_timeout_seconds():.0f}s），按不可发送处理"
            )
            project_id = None
        if not project_id:
            _NEGATIVE[credential_name] = time.monotonic()
            log.error(
                f"[PROJECT BACKFILL] {credential_name} 补齐失败："
                f"{_cooldown_seconds():.0f}s 内不再尝试，本次按不可发送处理"
            )
            return ""

        credential_data["project_id"] = project_id
        await _persist_project_id(credential_name, credential_data, project_id)
        _NEGATIVE.pop(credential_name, None)
        log.warning(
            f"[PROJECT BACKFILL] {credential_name} 补齐 project_id 成功: {project_id}"
        )
        return project_id
