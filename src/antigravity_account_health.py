"""Account-bound egress IP and regional eligibility checks for Antigravity."""

import ipaddress
import json
import time
from typing import Any, Mapping, Optional, Tuple

from log import log

from src.antigravity_error_classifier import classify_antigravity_403
from src.antigravity_business import antigravity_account_track
from src.httpx_client import get_async, post_async
from src.egress_probe import observe_egress
from src.proxy_groups import proxy_argument_from_network
from src.utils import get_antigravity_user_agent_for


def _first_value(payload: Mapping[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        value = payload.get(key)
        if value not in (None, ""):
            return value
    return None


def parse_egress_identity(payload: Mapping[str, Any]) -> Tuple[str, Optional[str]]:
    """Parse common operator IP-echo JSON formats without guessing an address."""
    raw_ip = _first_value(payload, ("ip", "query", "origin", "address"))
    if not raw_ip:
        raise ValueError("IP echo response does not contain an IP address")
    candidate = str(raw_ip).split(",", 1)[0].strip()
    try:
        normalized_ip = str(ipaddress.ip_address(candidate))
    except ValueError as exc:
        raise ValueError("IP echo response contains an invalid IP address") from exc

    raw_country = _first_value(
        payload,
        ("country_code", "countryCode", "country", "country_code2"),
    )
    country = str(raw_country).strip().upper() if raw_country else None
    return normalized_ip, country or None


def account_health_check_is_fresh(
    health: Mapping[str, Any],
    *,
    ttl_seconds: int,
    now: Optional[float] = None,
) -> bool:
    """Return whether any persisted health result is still within its TTL."""
    checked_at = health.get("eligibility_checked_at")
    if checked_at is None:
        return False
    current_time = time.time() if now is None else float(now)
    try:
        age = current_time - float(checked_at)
    except (TypeError, ValueError):
        return False
    return 0 <= age <= max(int(ttl_seconds), 0)


def account_health_is_fresh_eligible(
    health: Mapping[str, Any],
    *,
    ttl_seconds: int,
    now: Optional[float] = None,
) -> bool:
    """Return whether a persisted check is both fresh and request-eligible."""
    return (
        account_health_check_is_fresh(
            health, ttl_seconds=ttl_seconds, now=now
        )
        and health.get("binding_status") == "healthy"
        and health.get("eligibility_status") == "eligible"
    )


# 明确的不利证据：出口 IP 漂移、账号封禁。
# geo_blocked 不再作为拦截依据：地区资格判定误伤面大（出口 IP 波动、
# 检测路径与实际请求路径不一致等），缓存一条 geo_blocked 就会把
# 有额度的账号整体跳过导致无可用凭证；地区问题让请求自己失败走重试。
# 除此之外的状态（proxy_failed/error/unchecked）都是检测设施故障，
# 不包含任何账号证据，门控不应据此拦截账号。
_NEGATIVE_BINDING_STATES = frozenset({"proxy_drift"})
_NEGATIVE_ELIGIBILITY_STATES = frozenset({"account_blocked"})


def account_health_has_negative_evidence(health: Mapping[str, Any]) -> bool:
    """Return whether a persisted check holds positive evidence against the account.

    Only explicit negative evidence (IP drift, account block) may
    gate a request; detection-infrastructure failures must not.
    """
    return (
        health.get("binding_status") in _NEGATIVE_BINDING_STATES
        or health.get("eligibility_status") in _NEGATIVE_ELIGIBILITY_STATES
    )


def _response_payload(response: Any) -> Any:
    try:
        return response.json()
    except Exception:
        return None


def _safe_reason(response: Any, payload: Any) -> str:
    if payload is not None:
        try:
            value = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        except (TypeError, ValueError):
            value = str(payload)
    else:
        value = str(getattr(response, "text", "") or "")
    return value[:1000]


def _project_drift_note(
    credential_name: str,
    credential_data: Optional[Mapping[str, Any]],
    upstream_project: Any,
) -> str:
    """比对凭证 project_id 与上游 cloudaicompanionProject，返回可入库的标记。

    三类结论：
    - ``project_missing``：凭证没写 project_id（请求路径会尝试补齐）；
    - ``project_default``：凭证用的是授权流程写死的兜底项目，不属于该账号；
    - ``project_drift``：凭证有值但与上游不一致（可能账号侧换过项目，也可能是
      人工指定，因此只标记不改写）。
    """
    if not isinstance(upstream_project, str) or not upstream_project.strip():
        return ""
    upstream = upstream_project.strip()
    data = credential_data or {}
    stored = str(data.get("project_id") or "").strip()
    source = str(data.get("project_source") or "")
    if stored == upstream and source != "default":
        return ""

    from src.antigravity_project_backfill import DEFAULT_PROJECT_ID

    if not stored:
        note = f"project_missing: upstream={upstream}"
    elif source == "default" or stored == DEFAULT_PROJECT_ID:
        note = f"project_default: stored={stored} upstream={upstream}"
    else:
        note = f"project_drift: stored={stored} upstream={upstream}"
    log.warning(f"[HEALTH] credential={credential_name} {note}")
    return note


class GuardedHealthStorage:
    """Fence probe writes if credentials, routing or newer evidence changed."""
    def __init__(self, storage, network, credential_data):
        from src.credential_revision import REVISION_KEY
        self.storage = storage
        self.network = dict(network)
        self.revision = credential_data.get(REVISION_KEY)
        self.started_at = time.time()

    def __getattr__(self, name):
        return getattr(self.storage, name)

    async def update_antigravity_account_health(self, filename, **updates):
        return await self.storage.update_antigravity_account_health(
            filename, expected_network=self.network, expected_revision=self.revision,
            check_started_at=self.started_at, **updates,
        )


async def check_antigravity_account_health(
    *,
    storage: Any,
    credential_name: str,
    access_token: str,
    network: Mapping[str, Any],
    ip_check_url: str,
    api_base_url: str,
    checked_at: Optional[float] = None,
    credential_data: Optional[Mapping[str, Any]] = None,
    current_health: Optional[Mapping[str, Any]] = None,
) -> Mapping[str, Any]:
    """Check IP stability and eligibility through one account's bound proxy."""
    timestamp = time.time() if checked_at is None else float(checked_at)
    current = current_health
    if current is None:
        current = await storage.get_antigravity_account_health(credential_name)

    if not ip_check_url:
        return await storage.update_antigravity_account_health(
            credential_name,
            binding_status="unchecked",
            eligibility_status="error",
            eligibility_reason=(
                "ANTIGRAVITY_EGRESS_IP_CHECK_URL is not configured"
            ),
            eligibility_checked_at=timestamp,
        )

    try:
        proxy_url = proxy_argument_from_network(network)
        async def fetch_echo(resolved_proxy):
            return await get_async(
                ip_check_url,
                headers={"User-Agent": get_antigravity_user_agent_for(credential_data, credential_name)},
                timeout=15.0,
                proxy_url=resolved_proxy,
            )

        def parse_echo(response):
            payload = _response_payload(response)
            if not isinstance(payload, Mapping):
                raise ValueError("IP echo response is not a JSON object")
            return parse_egress_identity(payload)

        observation = await observe_egress(ip_check_url, proxy_url, fetch_echo, parse_echo)
        if observation.error_type in {"ReadError", "ReadTimeout"}:
            # The echo service could not be read. Preserve any stronger
            # negative evidence and distinguish this from a failed binding.
            if (account_health_has_negative_evidence(current)
                    or current.get("eligibility_status") in {"geo_blocked", "validation_required"}):
                return await storage.update_antigravity_account_health(
                    credential_name, eligibility_checked_at=timestamp,
                )
            return await storage.update_antigravity_account_health(
                credential_name,
                binding_status="unchecked",
                eligibility_status="error",
                eligibility_reason=f"IP echo read failed: {observation.error_type}",
                eligibility_checked_at=timestamp,
            )
        if observation.error_type:
            raise ValueError(observation.error_type)
        if observation.status != 200:
            return await storage.update_antigravity_account_health(
                credential_name,
                eligibility_reason=(
                    f"IP echo temporarily unavailable: HTTP {observation.status}"
                ),
                eligibility_checked_at=timestamp,
            )
        egress_ip, egress_country = observation.ip, observation.country
    except Exception as exc:
        return await storage.update_antigravity_account_health(
            credential_name,
            binding_status="proxy_failed",
            eligibility_status="error",
            eligibility_reason=f"IP check failed: {type(exc).__name__}: {exc}"[:1000],
            eligibility_checked_at=timestamp,
        )

    previous_ip = network.get("fixed_proxy_ip") or current.get("egress_ip")
    if previous_ip and previous_ip != egress_ip:
        return await storage.update_antigravity_account_health(
            credential_name,
            egress_ip=egress_ip,
            egress_country=egress_country,
            binding_status="proxy_drift",
            eligibility_status="unchecked",
            eligibility_reason=f"Egress IP changed from {previous_ip} to {egress_ip}",
            eligibility_checked_at=timestamp,
        )

    if network.get("exclusive_assignment"):
        in_use = await storage.is_antigravity_egress_ip_in_use(
            credential_name, egress_ip
        )
        if in_use:
            return await storage.update_antigravity_account_health(
                credential_name,
                egress_ip=egress_ip,
                egress_country=egress_country,
                binding_status="proxy_drift",
                eligibility_status="unchecked",
                eligibility_reason="出口 IP 已被其他账号占用，或仍处于账号删除后的 7 天保留期",
                eligibility_checked_at=timestamp,
            )

    headers = {
        "User-Agent": get_antigravity_user_agent_for(credential_data, credential_name),
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "Accept-Encoding": "gzip",
        "X-Aicode-Account-Track": antigravity_account_track(credential_data),
    }
    try:
        response = await post_async(
            f"{api_base_url.rstrip('/')}/v1internal:loadCodeAssist",
            json={"metadata": {"ideType": "ANTIGRAVITY"}},
            headers=headers,
            timeout=30.0,
            proxy_url=proxy_url,
            transport="antigravity",
        )
        payload = _response_payload(response)
        reason = _safe_reason(response, payload)
        decision = classify_antigravity_403(reason)
        drift_note = ""

        if response.status_code == 200 and isinstance(payload, Mapping):
            # 按官方客户端环境形状补发 fetchUserInfo / listExperiments（低频检查路径）
            warmup_project = payload.get("cloudaicompanionProject") or payload.get("projectId")
            if isinstance(warmup_project, Mapping):
                warmup_project = warmup_project.get("id")
            from src.google_oauth_api import warm_antigravity_environment

            await warm_antigravity_environment(
                api_base_url,
                headers,
                warmup_project,
                proxy_url=proxy_url,
                credential_data=credential_data,
            )
            drift_note = _project_drift_note(
                credential_name, credential_data, warmup_project
            )

        if decision.category == "geo_blocked":
            eligibility_status = "geo_blocked"
        elif response.status_code == 200 and isinstance(payload, Mapping) and (
            payload.get("currentTier") or payload.get("cloudaicompanionProject")
        ):
            eligibility_status = "eligible"
        elif response.status_code == 403 and decision.category == "account_forbidden":
            eligibility_status = "account_blocked"
        else:
            eligibility_status = "error"

        return await storage.update_antigravity_account_health(
            credential_name,
            egress_ip=egress_ip,
            egress_country=egress_country,
            binding_status="healthy",
            eligibility_status=eligibility_status,
            eligibility_reason=(
                f"{reason} | {drift_note}" if drift_note else reason
            )[:1000],
            eligibility_checked_at=timestamp,
        )
    except Exception as exc:
        # 资格调用异常（超时、连接重置等）是检测设施故障，不包含账号证据。
        # 出口 IP 已成功回显，绑定视为正常；资格状态保留上次结论，等待下次检查。
        return await storage.update_antigravity_account_health(
            credential_name,
            egress_ip=egress_ip,
            egress_country=egress_country,
            binding_status="healthy",
            eligibility_reason=(
                f"Eligibility check temporarily failed: {type(exc).__name__}: {exc}"
            )[:1000],
            eligibility_checked_at=timestamp,
        )
