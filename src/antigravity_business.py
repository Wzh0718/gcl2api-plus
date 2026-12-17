"""Gemini Teams / Workspace / Enterprise（Business AI Code）账号路由辅助。

1.5.32 实抓要点（见 reports/agy-cli-1.5.32-业务通道-2026-12-17.md）：

- 业务授权（unified business license）的 OAuth 登录使用
  ``antigravity_unified`` client + ``flexible-api`` scope；刷新时再按 scope
  参数降级到 cloud-platform / aicode 等具体 scope；
- 请求头新增 ``X-Aicode-Account-Track``：普通账号为 ``consumer``，业务账号为
  ``business``；
- 业务账号的启动配置与额度查询走
  ``businessaicode.googleapis.com/v1beta``：
  ``/projects/{project}/locations/{location}:fetchConfig?entitlement.userTier=...``、
  ``...:fetchQuotaStatus?entitlement.userTier=...``；
- 业务账号的生成请求走
  ``POST /v1beta/projects/{project}/locations/{location}:streamGenerateContent``
  （或 ``:generateContent``），请求体为 BAIC GenerateContentRequest。
"""

from __future__ import annotations

from typing import Any, Dict, Mapping, Optional

ACCOUNT_TRACK_CONSUMER = "consumer"
ACCOUNT_TRACK_BUSINESS = "business"

# 官方客户端识别到的业务档位/授权枚举（含 1.5.32 的 Team / PayGo 档位）。
BUSINESS_USER_TIERS = frozenset({
    "WS_GEMINI_TEAMS_STANDARD_TIER",
    "WS_GEMINI_TEAMS_PREMIUM_TIER",
    "WS_PAYGO_STANDARD_TIER",
    "WS_PAYGO_STARTER_TIER",
    "WS_AI_ULTRA_BUSINESS_TIER",
    "TEAMS_PREMIUM_TIER",
    "AGY_BUSINESS_PAYGO_TIER",
    "BUSINESS_AGENT_PLATFORM_PAYGO",
    "BUSINESS_LICENSED_ENTERPRISE",
})

# 业务生成请求体允许透传的 Vertex/Gemini 字段。CLI 的
# ``baicodeConverter.ToRequestPayload`` 会剔除 prompt_id / request_id /
# trajectory_id 等客户端会话字段后转成 BAIC protojson；网关侧同样只保留
# BAIC GenerateContentRequest 定义的字段。
_BUSINESS_REQUEST_FIELDS = (
    "contents",
    "systemInstruction",
    "tools",
    "toolConfig",
    "safetySettings",
    "generationConfig",
    "labels",
)


def normalize_tier_id(value: Any) -> str:
    """把 ``ws-gemini-teams-standard-tier`` / ``WS_GEMINI_TEAMS_STANDARD_TIER``
    统一为官方枚举字符串形式。"""
    if value is None:
        return ""
    text = str(value).strip()
    if not text:
        return ""
    if "-" in text and text == text.lower():
        return text.upper().replace("-", "_")
    return text


def business_user_tier(credential_data: Optional[Mapping[str, Any]]) -> str:
    """返回业务请求 ``entitlement.userTier`` 使用的枚举值；未知时返回空串。"""
    if not isinstance(credential_data, Mapping):
        return ""
    for key in ("user_tier", "business_user_tier", "paid_tier_id", "paid_tier"):
        value = credential_data.get(key)
        if isinstance(value, Mapping):
            value = value.get("id") or value.get("name")
        normalized = normalize_tier_id(value)
        if normalized:
            return normalized
    # 兼容旧网关只保存 paidTier id 的情况
    for key in ("paid_tier_kind", "tier_id"):
        normalized = normalize_tier_id(credential_data.get(key))
        if normalized:
            return normalized
    return ""


def antigravity_account_track(credential_data: Optional[Mapping[str, Any]]) -> str:
    """判定账号应使用 consumer 还是 business 通道。"""
    if not isinstance(credential_data, Mapping):
        return ACCOUNT_TRACK_CONSUMER
    explicit = str(
        credential_data.get("account_track")
        or credential_data.get("antigravity_account_track")
        or ""
    ).strip().lower()
    if explicit in {ACCOUNT_TRACK_BUSINESS, "gcp", "enterprise", "workspace"}:
        return ACCOUNT_TRACK_BUSINESS
    if explicit in {ACCOUNT_TRACK_CONSUMER, "personal"}:
        return ACCOUNT_TRACK_CONSUMER
    if credential_data.get("business") is True or credential_data.get("unified_business") is True:
        return ACCOUNT_TRACK_BUSINESS
    auth_method = str(credential_data.get("auth_method") or "").strip().lower()
    if auth_method in {"gcp", "enterprise", "business", "workspace"}:
        return ACCOUNT_TRACK_BUSINESS
    tier = business_user_tier(credential_data)
    raw_tier = str(
        credential_data.get("user_tier")
        or credential_data.get("paid_tier_id")
        or credential_data.get("paid_tier")
        or ""
    ).strip().lower()
    if (
        tier in BUSINESS_USER_TIERS
        or raw_tier.startswith("ws-")
        or "teams" in raw_tier
        or "business" in raw_tier
    ):
        return ACCOUNT_TRACK_BUSINESS
    return ACCOUNT_TRACK_CONSUMER


def is_antigravity_business_credential(credential_data: Optional[Mapping[str, Any]]) -> bool:
    return antigravity_account_track(credential_data) == ACCOUNT_TRACK_BUSINESS


def business_location(credential_data: Optional[Mapping[str, Any]]) -> str:
    """BAIC 路径里的 location，官方统一token 保存为 ``region``（如 global）。"""
    if not isinstance(credential_data, Mapping):
        return "global"
    for key in ("region", "location", "license_location", "business_location"):
        value = str(credential_data.get(key) or "").strip()
        if value:
            return value
    return "global"


def business_license_location(credential_data: Optional[Mapping[str, Any]]) -> str:
    if not isinstance(credential_data, Mapping):
        return "global"
    for key in ("license_location", "region", "location", "business_location"):
        value = str(credential_data.get(key) or "").strip()
        if value:
            return value
    return "global"


def unified_scope_list(*, business: bool) -> list[str]:
    """官方 1.5.32 刷新统一 token 时使用的 scope 集合。"""
    from src.utils import ANTIGRAVITY_AICODE_SCOPE, ANTIGRAVITY_UNIFIED_SCOPES

    scopes = list(ANTIGRAVITY_UNIFIED_SCOPES)
    if business and ANTIGRAVITY_AICODE_SCOPE not in scopes:
        scopes.append(ANTIGRAVITY_AICODE_SCOPE)
    return scopes


def build_business_generate_payload(
    inner_request: Mapping[str, Any],
    model: str,
    credential_data: Optional[Mapping[str, Any]],
) -> Dict[str, Any]:
    """把网关内部的 Gemini/Vertex 请求转换为 BAIC GenerateContentRequest。

    与官方 ``baicodeConverter`` 一致：会话/请求 ID 字段（sessionId、requestId、
    trajectory 等）不进 body，改为 HTTP 头传递；BAIC request 只接受 content /
    systemInstruction / tools / toolConfig / safetySettings / generationConfig /
    labels，外加 model 与 entitlement。
    """
    body: Dict[str, Any] = {}
    if isinstance(inner_request, Mapping):
        for key in _BUSINESS_REQUEST_FIELDS:
            if key in inner_request:
                body[key] = inner_request[key]
    body["model"] = model
    entitlement: Dict[str, str] = {}
    tier = business_user_tier(credential_data)
    if tier:
        entitlement["userTier"] = tier
    location = business_license_location(credential_data)
    if location:
        entitlement["licenseLocation"] = location
    if entitlement:
        body["entitlement"] = entitlement
    return body


def normalize_antigravity_credential(raw: Mapping[str, Any]) -> Dict[str, Any]:
    """兼容官方 CLI 统一登录 token 文件格式（``antigravity-oauth-token-unified``）。

    官方 CLI 保存的文件形如::

        {"token": {"access_token": "...", "refresh_token": "...", "expiry": "..."},
         "auth_method": "gcp", "unified": true,
         "id_token_email": "...", "project_id": "...", "region": "global",
         "user_tier": "WS_GEMINI_TEAMS_STANDARD_TIER", ...}

    网关的凭证格式是扁平字段（``token``/``access_token`` 为字符串）。这里只在
    检测到官方嵌套/统一格式时转换，旧凭证原样返回。
    """
    if not isinstance(raw, Mapping):
        return dict(raw)  # type: ignore[arg-type]
    data: Dict[str, Any] = dict(raw)
    token_obj = raw.get("token")
    is_unified = (
        isinstance(token_obj, Mapping)
        or bool(raw.get("unified"))
        or (
            str(raw.get("auth_method") or "").strip().lower() in {
                "consumer", "gcp", "enterprise", "workspace",
            }
            and bool(raw.get("refresh_token") or isinstance(token_obj, Mapping))
        )
    )
    if isinstance(token_obj, Mapping):
        data.pop("token", None)
        access = token_obj.get("access_token") or token_obj.get("token") or ""
        data["access_token"] = str(access or "")
        data["token"] = str(access or "")
        for key in ("refresh_token", "expiry", "expires_at"):
            if token_obj.get(key) and not data.get(key):
                data[key] = token_obj[key]
        if token_obj.get("refresh_token"):
            data["refresh_token"] = token_obj["refresh_token"]
    if is_unified:
        data["unified"] = True
        if not data.get("user_email") and raw.get("id_token_email"):
            data["user_email"] = raw.get("id_token_email")
        # 没有显式 client 的统一 token 使用 1.5.32 官方 unified client。
        if not data.get("oauth_client_key") and not data.get("client_id"):
            from src.utils import (
                ANTIGRAVITY_UNIFIED_CLIENT_ID,
                ANTIGRAVITY_UNIFIED_CLIENT_SECRET,
            )

            data["oauth_client_key"] = "antigravity_unified"
            data["client_id"] = ANTIGRAVITY_UNIFIED_CLIENT_ID
            data["client_secret"] = ANTIGRAVITY_UNIFIED_CLIENT_SECRET
        if not data.get("token_scopes"):
            data["token_scopes"] = unified_scope_list(
                business=antigravity_account_track(data) == ACCOUNT_TRACK_BUSINESS
            )
    return data
