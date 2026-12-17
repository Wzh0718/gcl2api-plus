"""Antigravity 官方客户端 bootstrap 序列补全（best-effort）。

真实客户端（实抓 2026-11-23，agy 1.5.9）在一次会话开始时会先打三类端点：

1. ``POST /v1internal:fetchAdminControls``  body ``{"project": "<project>"}``
2. ``GET  https://aicode.googleapis.com/v1alpha:fetchConfig``  空 body
3. ``POST /v1internal:writeTrajectoryAcls``  body ``{"trajectoryId": "<uuid>"}``（每条轨迹一次）

网关此前只调用 loadCodeAssist / fetchAvailableModels / retrieveUserQuotaSummary
等，1 与 3 完全缺失，2 也从未调用。本模块只负责补齐，不参与请求主链路决策：

* 全部失败静默降级，绝不把 bootstrap 失败变成请求失败；
* 账号级端点（1、2）按「每账号每天一次」去重，避免把低频端点打成高频特征；
* 轨迹级端点（3）由调用方按 trajectory_id 去重一次。

开关：默认开启；设 ``ANTIGRAVITY_CLIENT_BOOTSTRAP_ENABLED=0`` 可关闭。
``fetchConfig`` 走 ``aicode.googleapis.com``，该主机已写入 native 传输的
默认白名单（``src/agy_native_transport.py``），无需额外环境变量。
"""

from __future__ import annotations

import os
import time
from typing import Any, Dict, Optional

from log import log

_CONFIG_KEY = "antigravity_client_bootstrap_enabled"
_SEEN_TTL_SECONDS = 24 * 3600
_AICODE_CONFIG_URL = "https://aicode.googleapis.com/v1alpha:fetchConfig"
# CLI 启动时会拉一次公开版本清单（无 Authorization，Go 默认 UA）。
_UPDATER_MANIFEST_URL = (
    "https://antigravity-cli-auto-updater-974169037036.us-central1.run.app"
    "/manifests/linux_amd64.json"
)

# 进程内去重：Redis 不可用时的退路，单进程语义与缓存后端一致。
_memory_seen: Dict[str, float] = {}


def bootstrap_enabled() -> bool:
    """默认开启；只有显式设置为假值时才关闭。"""
    raw = os.getenv("ANTIGRAVITY_CLIENT_BOOTSTRAP_ENABLED", "").strip().lower()
    if not raw:
        return True
    return raw not in {"0", "false", "no", "off"}


def _memory_claim(key: str, ttl: int) -> bool:
    now = time.time()
    expired = [k for k, exp in _memory_seen.items() if exp <= now]
    for k in expired:
        _memory_seen.pop(k, None)
    if key in _memory_seen:
        return False
    _memory_seen[key] = now + ttl
    return True


async def _claim_once(key: str, ttl: int = _SEEN_TTL_SECONDS) -> bool:
    """抢占「今天已跑过」标记。Redis 可用时多进程共享，否则退回进程内。"""
    try:
        from src.redis_config import create_redis_client_from_env

        client = create_redis_client_from_env()
    except Exception:
        client = None
    if client is None:
        return _memory_claim(key, ttl)
    try:
        claimed = await client.set(key, "1", nx=True, ex=ttl)
        return bool(claimed)
    except Exception as exc:  # noqa: BLE001 - 缓存故障不得影响请求
        log.debug(f"[AGY BOOTSTRAP] redis claim 失败，退回进程内: {exc}")
        return _memory_claim(key, ttl)
    finally:
        try:
            await client.aclose()
        except Exception:
            pass


async def _post_fetch_admin_controls(
    *, access_token: str, project_id: str, proxy_url: Any, credential_data: Dict[str, Any], credential_name: str
) -> Optional[int]:
    from src.api.antigravity import _post_with_host_fallback, build_antigravity_headers

    headers = build_antigravity_headers(
        access_token, credential_data=credential_data, credential_name=credential_name
    )
    response = await _post_with_host_fallback(
        "/v1internal:fetchAdminControls",
        headers,
        json_body={"project": project_id},
        proxy_url=proxy_url,
        timeout=20.0,
    )
    return getattr(response, "status_code", None)


async def _post_project_endpoint(
    endpoint: str,
    *,
    access_token: str,
    project_id: str,
    proxy_url: Any,
    credential_data: Dict[str, Any],
    credential_name: str,
) -> Optional[int]:
    """CLI 实抓里 fetchUserInfo / listExperiments 的 body 都是 {"project": ...}。"""
    from src.api.antigravity import _post_with_host_fallback, build_antigravity_headers

    headers = build_antigravity_headers(
        access_token, credential_data=credential_data, credential_name=credential_name
    )
    response = await _post_with_host_fallback(
        endpoint,
        headers,
        json_body={"project": project_id},
        proxy_url=proxy_url,
        timeout=20.0,
    )
    return getattr(response, "status_code", None)


async def _get_aicode_fetch_config(
    *, access_token: str, proxy_url: Any, credential_data: Dict[str, Any], credential_name: str
) -> Optional[int]:
    from src.agy_native_transport import agy_native_transport
    from src.api.antigravity import build_antigravity_headers

    headers = build_antigravity_headers(
        access_token, credential_data=credential_data, credential_name=credential_name
    )
    headers.pop("Content-Type", None)
    response = await agy_native_transport.request(
        "GET", _AICODE_CONFIG_URL, headers=headers, proxy_url=proxy_url, timeout=20.0
    )
    return getattr(response, "status_code", None)


async def _get_business_fetch_config(
    *,
    access_token: str,
    project_id: str,
    proxy_url: Any,
    credential_data: Dict[str, Any],
    credential_name: str,
) -> Optional[int]:
    """1.5.32 业务账号启动配置：BAIC fetchConfig（带 entitlement.userTier）。"""
    from urllib.parse import quote, urlencode

    from config import get_antigravity_business_api_url
    from src.agy_native_transport import agy_native_transport
    from src.api.antigravity import build_antigravity_headers
    from src.antigravity_business import business_location, business_user_tier

    base = (await get_antigravity_business_api_url()).rstrip("/")
    url = (
        f"{base}/v1beta/projects/{quote(project_id, safe='')}"
        f"/locations/{quote(business_location(credential_data), safe='')}:fetchConfig"
    )
    tier = business_user_tier(credential_data)
    if tier:
        url += "?" + urlencode({"entitlement.userTier": tier})
    headers = build_antigravity_headers(
        access_token, credential_data=credential_data, credential_name=credential_name
    )
    headers["X-Aicode-Account-Track"] = "business"
    headers["X-Goog-User-Project"] = project_id
    headers.pop("Content-Type", None)
    response = await agy_native_transport.request(
        "GET", url, headers=headers, proxy_url=proxy_url, timeout=20.0
    )
    return getattr(response, "status_code", None)


async def _get_updater_manifest(*, proxy_url: Any = ...) -> Optional[int]:
    """CLI 的版本清单检查：GET，无 Authorization，UA 为 Go-http-client/2.0。"""
    from src.agy_native_transport import agy_native_transport

    response = await agy_native_transport.request(
        "GET",
        _UPDATER_MANIFEST_URL,
        headers={"User-Agent": "Go-http-client/2.0", "Accept-Encoding": "gzip"},
        proxy_url=proxy_url,
        timeout=10.0,
    )
    return getattr(response, "status_code", None)


async def bootstrap_account_session(
    *,
    credential_name: str,
    access_token: str,
    project_id: str,
    proxy_url: Any = ...,
    credential_data: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """账号级 bootstrap：每账号每天一次，失败不抛。"""
    result: Dict[str, Any] = {
        "skipped": True,
        "admin_controls": None,
        "fetch_config": None,
        "user_info": None,
        "experiments": None,
        "updater": None,
    }
    if not bootstrap_enabled() or not access_token or not project_id:
        return result
    key = f"agy:bootstrap:{credential_name}:{time.strftime('%Y%m%d')}"
    if not await _claim_once(key):
        return result
    result["skipped"] = False
    data = dict(credential_data or {})
    from src.antigravity_business import is_antigravity_business_credential

    if is_antigravity_business_credential(data):
        # 1.5.32 业务会话不把 startup/quota 请求发往 consumer 端点。
        try:
            result["fetch_config"] = await _get_business_fetch_config(
                access_token=access_token,
                project_id=project_id,
                proxy_url=proxy_url,
                credential_data=data,
                credential_name=credential_name,
            )
        except Exception as exc:  # noqa: BLE001
            log.debug(
                f"[AGY BOOTSTRAP] business fetchConfig 失败: {type(exc).__name__}: {exc}"
            )
        try:
            result["updater"] = await _get_updater_manifest(proxy_url=proxy_url)
        except Exception as exc:  # noqa: BLE001
            log.debug(f"[AGY BOOTSTRAP] updater manifest 失败: {type(exc).__name__}: {exc}")
        log.info(
            f"[AGY BOOTSTRAP] {credential_name} business fetch_config="
            f"{result['fetch_config']} updater={result['updater']}"
        )
        return result

    try:
        result["admin_controls"] = await _post_fetch_admin_controls(
            access_token=access_token, project_id=project_id, proxy_url=proxy_url,
            credential_data=data, credential_name=credential_name,
        )
    except Exception as exc:  # noqa: BLE001
        log.debug(f"[AGY BOOTSTRAP] fetchAdminControls 失败: {type(exc).__name__}: {exc}")
    try:
        result["fetch_config"] = await _get_aicode_fetch_config(
            access_token=access_token, proxy_url=proxy_url,
            credential_data=data, credential_name=credential_name,
        )
    except Exception as exc:  # noqa: BLE001
        log.debug(f"[AGY BOOTSTRAP] fetchConfig 失败: {type(exc).__name__}: {exc}")
    # 2026-12-01 agy CLI 1.5.20 mitm 实抓：启动序列里还有这两个 project 级端点，
    # 每次会话各打 1–2 次，body 都是 {"project": ...}。
    for field, endpoint in (
        ("user_info", "/v1internal:fetchUserInfo"),
        ("experiments", "/v1internal:listExperiments"),
    ):
        try:
            result[field] = await _post_project_endpoint(
                endpoint,
                access_token=access_token,
                project_id=project_id,
                proxy_url=proxy_url,
                credential_data=data,
                credential_name=credential_name,
            )
        except Exception as exc:  # noqa: BLE001
            log.debug(f"[AGY BOOTSTRAP] {endpoint} 失败: {type(exc).__name__}: {exc}")
    # 版本清单检查与账号无关，放在最后，失败只记录。
    try:
        result["updater"] = await _get_updater_manifest(proxy_url=proxy_url)
    except Exception as exc:  # noqa: BLE001
        log.debug(f"[AGY BOOTSTRAP] updater manifest 失败: {type(exc).__name__}: {exc}")
    log.info(
        f"[AGY BOOTSTRAP] {credential_name} admin_controls={result['admin_controls']} "
        f"fetch_config={result['fetch_config']} user_info={result['user_info']} "
        f"experiments={result['experiments']} updater={result['updater']}"
    )
    return result


async def write_trajectory_acl(
    *,
    credential_name: str,
    trajectory_id: str,
    access_token: str,
    proxy_url: Any = ...,
    credential_data: Optional[Dict[str, Any]] = None,
) -> bool:
    """轨迹级 bootstrap：每条 trajectory 一次，失败返回 False。"""
    if not bootstrap_enabled() or not access_token or not trajectory_id:
        return False
    key = f"agy:trajacl:{credential_name}:{trajectory_id}"
    if not await _claim_once(key):
        return False
    from src.api.antigravity import _post_with_host_fallback, build_antigravity_headers

    try:
        headers = build_antigravity_headers(
            access_token, credential_data=dict(credential_data or {}), credential_name=credential_name
        )
        response = await _post_with_host_fallback(
            "/v1internal:writeTrajectoryAcls",
            headers,
            json_body={"trajectoryId": trajectory_id},
            proxy_url=proxy_url,
            timeout=20.0,
        )
        status = getattr(response, "status_code", None)
        log.info(f"[AGY BOOTSTRAP] writeTrajectoryAcls {credential_name} status={status}")
        return status == 200
    except Exception as exc:  # noqa: BLE001
        log.debug(f"[AGY BOOTSTRAP] writeTrajectoryAcls 失败: {type(exc).__name__}: {exc}")
        return False
