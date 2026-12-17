"""
Antigravity API Client - Handles communication with Google's Antigravity API
处理与 Google Antigravity API 的通信
"""

import asyncio
import hashlib
import inspect
import json
import math
import os
import random
import re
import time
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Dict, List, Optional, Callable, Set, Tuple, Mapping
from urllib.parse import quote, urlencode

from src.antigravity_400_classifier import upstream_error_log_detail
from src.antigravity_ttft import FirstOutputBudget, FirstOutputTimeoutError, gate_first_output
from src.request_capture import record_local_capture, bind_capture_credential
from src.late_response import current_observation, is_detached, observed_request, observed_stream
from src.antigravity_usage import AccountUsageLimitReached, begin_account_usage
from src.rate_limits import (
    CREDITS_EXHAUSTED_MARKER,
    RateLimit,
    retry_after_seconds,
    upstream_rate_limit,
    with_reset_at,
)
from src.claude_routing import bind_claude_request, bind_claude_stream

import httpx
from fastapi import Response
from config import (
    get_antigravity_api_url,
    get_antigravity_api_url_candidates,
    get_antigravity_business_api_url,
    get_antigravity_model_fallback_chain,
    get_antigravity_network_check_enabled,
    get_antigravity_stream2nostream,
    get_antigravity_ttft_fallback_seconds,
    get_auto_ban_error_codes,
)
from log import log

from src.credential_manager import credential_manager
from src.httpx_client import (
    get_async,
    get_decoded_response_headers,
    stream_post_async,
    post_async,
)
from src.antigravity_business import (
    ACCOUNT_TRACK_BUSINESS,
    antigravity_account_track,
    build_business_generate_payload,
    business_location,
    business_user_tier,
    is_antigravity_business_credential,
)
from src.stream_guard import aclose_quietly, finish_cleanup
from src.models import Model, model_to_dict
from src.redis_config import create_redis_client_from_env, redis_socket_timeouts
from src.antigravity_error_classifier import (
    MODEL_CAPACITY_MARKER,
    Antigravity403Decision,
    classify_antigravity_403,
    is_model_capacity_exhausted,
)
from src.antigravity_capacity_window import (
    capacity_window_remaining,
    record_capacity_window,
    should_log_skip,
)
from src.antigravity_failure_policy import (
    apply_action,
    apply_hold,
    decide,
    decide_failure,
)
from src.antigravity_quarantine import (
    quarantine_account,
    should_disable_after_403,
    should_release_after_403,
)
from src.model_fallback_trace import (
    REASON_CAPACITY_503,
    REASON_CAPACITY_WINDOW,
    REASON_NO_CREDENTIAL,
    REASON_TTFT_TIMEOUT,
    ModelFallbackTrace,
)
from src.antigravity_model_catalog import UnknownAntigravityModelError
from src.antigravity_dynamic_warmup import (
    note_dynamic_warmup_outcome,
    release_dynamic_warmup_slot,
)

# 导入共同的基础功能
from src.api.text_retry import alternate_account, text_retry_decision
from src.api.text_retry_trace import TextRetryTrace
from src.api.text_retry import is_image_request as is_antigravity_image_request
from src.api.utils import (
    check_should_auto_ban,
    handle_auto_ban,
    is_relay_transport_failure,
    relay_failure_tag,
    strip_relay_failure_header,
    handle_error_with_retry,
    get_retry_config,
    record_api_call_success,
    record_api_call_error,
    parse_and_log_cooldown,
    collect_streaming_response,
)
from src.billing import extract_model_version, extract_usage_metadata, get_billing_recorder
from src.dingtalk_alert import (
    all_accounts_are_unavailable,
    send_all_accounts_unavailable_alert,
)

# ==================== 全局凭证管理器 ====================

# 使用全局单例 credential_manager，自动初始化


# ==================== 会话状态管理 ====================

SESSION_TTL_SECONDS = 6 * 60 * 60
MAX_SESSION_STATES = 1024
# 无显式 sessionId 时的会话复用：同一「账号 × 调用方 × 模型 × 时间桶」共享一条
# trajectory，让 request_step 自然递增（真实客户端不会 100% 停在 step=1）。
# 比例由 ANTIGRAVITY_SESSION_REUSE_RATIO 控制，0 = 完全保持旧行为。
SESSION_REUSE_BUCKET_SECONDS = 900
SESSION_MAX_STEPS = 30
_MAX_SESSION_LOCKS = 4096
IMAGE_MODEL_CACHE_TTL_SECONDS = 5 * 60
MAX_IMAGE_MODEL_CACHE_ENTRIES = 128
IMAGE_MODEL_CAPACITY_MARKER = MODEL_CAPACITY_MARKER
IMAGE_CAPACITY_MAX_RETRIES = 2
IMAGE_CAPACITY_DEFAULT_RETRY_DELAY_SECONDS = 1.0
IMAGE_CAPACITY_MAX_RETRY_DELAY_SECONDS = 60.0
_REDIS_KEY_PREFIX = "antigravity:session:"


@dataclass
class AntigravitySessionState:
    conversation_id: str
    trajectory_id: str
    session_id: str
    step_index: int
    created_at: float
    last_used_at: float
    allocation_backend: str = "new_request"
    allocation_key_ref: str = ""


@dataclass(frozen=True)
class Antigravity403HandlingResult:
    decision: Antigravity403Decision
    should_retry: bool
    cooldown_until: Optional[float] = None
    # 地区拒绝/绑定异常：换掉出口 IP 后可以用同一账号重试本次请求
    rebind_retry: bool = False
    # 是否停用账号。判定需要账号健康与 AUTO_BAN 配置上下文，因此留在 403
    # 处理器里；写入统一由 failure policy 的 apply_action 执行。
    disable_account: bool = False


@dataclass(frozen=True)
class ImageUpstreamAttempt:
    host: str
    status_code: Optional[int]
    elapsed_seconds: float
    error: Optional[str] = None


@dataclass(frozen=True)
class ImageUpstreamResult:
    response: Any
    host: str
    attempts: Tuple[ImageUpstreamAttempt, ...]


# 内存回退存储
_session_states: Dict[str, AntigravitySessionState] = {}
_image_available_models_cache: Dict[str, Tuple[float, Set[str]]] = {}

# Redis 客户端（懒初始化，REDIS_URL 存在时使用）
_redis_client = None
_redis_checked = False
_redis_init_lock = asyncio.Lock()


async def _get_redis():
    """懒初始化 Redis 客户端，REDIS_URL 未设置时返回 None。"""
    global _redis_client, _redis_checked
    if _redis_checked:
        return _redis_client
    async with _redis_init_lock:
        if _redis_checked:
            return _redis_client
        try:
            connect_timeout, socket_timeout = redis_socket_timeouts()
            client = create_redis_client_from_env(
                decode_responses=True,
                socket_connect_timeout=connect_timeout,
                socket_timeout=socket_timeout,
            )
            if client is not None:
                try:
                    await client.ping()
                except BaseException:
                    await client.aclose()
                    raise
                _redis_client = client
                log.info("[SESSION] Redis session store enabled")
        except Exception as e:
            log.warning(
                f"[SESSION] Redis unavailable, falling back to in-memory: {type(e).__name__}"
            )
        _redis_checked = True
        return _redis_client


def _extract_first_user_text(request_payload: Dict[str, Any]) -> str:
    contents = request_payload.get("contents", [])
    if not isinstance(contents, list):
        return ""
    for content in contents:
        if not isinstance(content, dict) or content.get("role") != "user":
            continue
        parts = content.get("parts", [])
        if not isinstance(parts, list):
            continue
        for part in parts:
            if isinstance(part, dict) and part.get("text"):
                return str(part["text"])
    return ""


def _session_key(
    request_payload: Dict[str, Any],
    model: str = "",
    credential_key: Optional[str] = None,
    *,
    reuse_ratio: float = 0.0,
    bucket_seconds: int = SESSION_REUSE_BUCKET_SECONDS,
) -> str:
    """Resolve the upstream conversation key.

    ``sessionId`` is the explicit continuation contract and always wins.
    Without it, identical text is still not evidence that two requests belong
    to one conversation — but a caller that never sends ``sessionId`` produces
    ``request_step == 1`` forever, which no real client does. So a fraction of
    uncorrelated traffic (``reuse_ratio``) is bucketed by
    account × caller × model × time window and shares one trajectory.
    """
    from src.claude_routing import current_api_key_id

    session_id = request_payload.get("sessionId")
    if session_id:
        identity = [credential_key or "", current_api_key_id(), model, str(session_id)]
        digest = hashlib.sha256(json.dumps(identity).encode("utf-8")).hexdigest()
        return f"explicit:v2:{digest}"

    # 未开启复用：保持旧行为（一次请求一条 trajectory）。
    if reuse_ratio <= 0:
        return "request:" + uuid.uuid4().hex

    bucket = int(time.time() // max(int(bucket_seconds), 60))
    identity = [credential_key or "", current_api_key_id(), model, str(bucket)]
    digest = hashlib.sha256(json.dumps(identity).encode("utf-8")).hexdigest()
    # 按稳定哈希决定本次是否落在复用组，避免同一调用方忽真忽假。
    if int(digest[:8], 16) % 1000 >= int(reuse_ratio * 1000):
        return "request:" + uuid.uuid4().hex
    return f"derived:v1:{digest}"


def _prune_session_states(now: float) -> None:
    expired = [k for k, s in _session_states.items() if now - s.last_used_at > SESSION_TTL_SECONDS]
    for k in expired:
        _session_states.pop(k, None)
    if len(_session_states) <= MAX_SESSION_STATES:
        return
    overflow = len(_session_states) - MAX_SESSION_STATES
    oldest = sorted(_session_states.items(), key=lambda item: item[1].last_used_at)
    for k, _ in oldest[:overflow]:
        _session_states.pop(k, None)


def _derive_session_id(first_user_text: str, credential_key: Optional[str]) -> str:
    """派生 sessionId，对齐真实 hub 客户端：安装级稳定的负 int64 字符串
    （2.23.1/2.25.0 实抓均为同一负值，跨会话、跨请求不变）。

    网关按账号维度稳定：同一 credential 的所有会话共享同一 sessionId；
    无 credential_key 时回退到首条用户文本/随机派生（保持负值格式）。
    """
    if credential_key:
        digest = hashlib.sha256(f"agy-session:{credential_key}".encode("utf-8")).digest()
        val = int.from_bytes(digest[:8], "big") & 0x7FFFFFFFFFFFFFFF
        return str(-val - 1)
    if first_user_text:
        digest = hashlib.sha256(first_user_text.encode("utf-8")).digest()
        session_id_val = int.from_bytes(digest[:8], "big") & 0x7FFFFFFFFFFFFFFF
        return str(-session_id_val - 1)
    return str(-(uuid.uuid4().int % 9_000_000_000_000_000_000) - 1)


def _make_new_state(
    first_user_text: str, now: float, credential_key: Optional[str] = None
) -> AntigravitySessionState:
    return AntigravitySessionState(
        conversation_id=str(uuid.uuid4()),
        trajectory_id=str(uuid.uuid4()),
        session_id=_derive_session_id(first_user_text, credential_key),
        step_index=1,
        created_at=now,
        last_used_at=now,
    )


# One server-side operation covers initialization, allocation, step cap and TTL renewal.
_SESSION_ALLOCATE_LUA = """
local raw = redis.call('GET', KEYS[1])
local state
local max_steps = tonumber(ARGV[4])
if raw then
    state = cjson.decode(raw)
    state.step_index = state.step_index + 1
    if max_steps and state.step_index > max_steps then
        state = cjson.decode(ARGV[1])
    end
    state.last_used_at = tonumber(ARGV[2])
else
    state = cjson.decode(ARGV[1])
end
local result = cjson.encode(state)
redis.call('SET', KEYS[1], result, 'EX', ARGV[3])
return result
"""


# Same-conversation allocations are serialized so concurrent requests cannot
# receive out-of-order step numbers (the upstream compares last_step_index).
_session_locks: Dict[str, asyncio.Lock] = {}


def _session_lock(key: str) -> asyncio.Lock:
    lock = _session_locks.get(key)
    if lock is None:
        if len(_session_locks) > _MAX_SESSION_LOCKS:
            _session_locks.clear()
        lock = asyncio.Lock()
        _session_locks[key] = lock
    return lock


async def _get_session_state(
    request_payload: Dict[str, Any],
    model: str = "",
    credential_key: Optional[str] = None,
) -> AntigravitySessionState:
    from config import (
        get_antigravity_session_bucket_seconds,
        get_antigravity_session_max_steps,
        get_antigravity_session_reuse_ratio,
    )

    now = time.time()
    reuse_ratio = await get_antigravity_session_reuse_ratio()
    max_steps = await get_antigravity_session_max_steps()
    bucket_seconds = await get_antigravity_session_bucket_seconds()
    key = _session_key(
        request_payload,
        model,
        credential_key,
        reuse_ratio=reuse_ratio,
        bucket_seconds=bucket_seconds,
    )
    first_user_text = _extract_first_user_text(request_payload)
    from src.operational_audit import reference
    def allocated(state, backend):
        return replace(state, allocation_backend=backend, allocation_key_ref=reference(key))

    # 未开启复用（或无显式 sessionId）时仍是一条请求一条 trajectory。
    if key.startswith("request:"):
        return allocated(_make_new_state(first_user_text, now, credential_key), "new_request")

    async with _session_lock(key):
        redis = await _get_redis()
        if redis is not None:
            redis_key = f"{_REDIS_KEY_PREFIX}{key}"
            try:
                initial = _make_new_state(first_user_text, now, credential_key)
                raw = await redis.eval(
                    _SESSION_ALLOCATE_LUA, 1, redis_key,
                    json.dumps(initial.__dict__), str(now), SESSION_TTL_SECONDS,
                    str(max_steps),
                )
                return allocated(AntigravitySessionState(**json.loads(raw)), "redis")
            except Exception as e:
                log.warning(
                    f"[SESSION] Redis error, falling back to memory: {type(e).__name__}"
                )

        # 内存回退
        _prune_session_states(now)
        state = _session_states.get(key)
        if state:
            state.step_index += 1
            if state.step_index > max_steps:
                state = _make_new_state(first_user_text, now, credential_key)
            state.last_used_at = now
            _session_states[key] = state
            return allocated(state, "memory")
        state = _make_new_state(first_user_text, now, credential_key)
        _session_states[key] = state
        return allocated(state, "memory")


def _generate_request_id(conversation_id: str, trajectory_id: str, step: int) -> str:
    unix_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    return f"agent/{conversation_id}/{unix_ms}/{trajectory_id}/{step}"


def _build_labels(model: str, state: AntigravitySessionState) -> Dict[str, str]:
    """构建 labels 全集，对齐真实客户端 wire schema。

    键集以 2026-12-01 对 agy CLI 1.5.20 的实抓为准（mitm 抓
    ``v1internal:streamGenerateContent``）：共 10 个键，按字母序输出：

        cascade_id, last_step_index, model_enum, request_id, root_cascade_id,
        trajectory_id, trajectory_source, used_claude,
        used_claude_conservative, used_non_gemini_model

    需要纠正的历史结论：2026-11-30 的 e58e1fe 据 strings 精确匹配为 0 就把
    root_cascade_id / used_* 收敛成 5 键——实抓证明 1.5.20 仍然发送这些键
    （值在运行期拼装，strings 搜不到不代表不下发）。真正新增的是
    ``trajectory_source``。

    model_enum 必须填服务端 fetchAvailableModels 下发的枚举名，而非模型 ID。
    步进编号从 0 开始；request_id 同一轨迹内恒为 <trajectory_id>-0。
    """
    from src.antigravity_model_catalog import get_model_enum

    label_step = max(state.step_index - 1, 0)
    lowered = (model or "").lower()
    is_claude = "claude" in lowered
    is_gemini = lowered.startswith("gemini")
    return {
        "cascade_id": state.conversation_id,
        "last_step_index": str(label_step),
        "model_enum": get_model_enum(model),
        "request_id": f"{state.trajectory_id}-0",
        "root_cascade_id": state.conversation_id,
        "trajectory_id": state.trajectory_id,
        "trajectory_source": "CORTEX_TRAJECTORY_SOURCE_CLI",
        "used_claude": "true" if is_claude else "false",
        "used_claude_conservative": "false",
        "used_non_gemini_model": "false" if (is_gemini or not lowered) else "true",
    }


async def wrap_cli_request(
    gemini_request: Dict[str, Any],
    model: str,
    project_id: str,
    user_email: Optional[str] = None,
    credential_key: Optional[str] = None,
    credential_data: Optional[Dict[str, Any]] = None,
    *,
    skip_prompt_fusion: bool = False,
) -> Tuple[Dict[str, Any], str]:
    """
    将 Gemini 格式请求包装成 Antigravity hub 格式（对齐 2.28.2 实抓信封）。
    返回 (payload, request_id)。

    user_email 为 None 或 gmail/googlemail 邮箱时保持 antigravity 指纹；
    其他邮箱（如企业/教育账号）改用 jetski 指纹（对齐 Antigravity-Manager）。
    credential_key 用于派生账号级稳定 sessionId 和按账号刷新模型目录。
    """
    from src.claude_routing import enforce_key_model
    enforce_key_model(model)
    if (not skip_prompt_fusion and not getattr(gemini_request, 'workflow_contract', None)
            and not getattr(gemini_request, 'preserve_output_format', False)
            and credential_key and credential_data and not is_antigravity_image_request(model, gemini_request)):
        from src.prompt_fusion import fuse_request
        gemini_request = await fuse_request(gemini_request, model, credential_key, credential_data)
    inner = dict(gemini_request)

    # 基线提示词在选号前只埋占位符，这里按账号的 hub 构建替换成对应版本，
    # 保证 system 基线与该账号 UA 声明的版本一致（混淆不覆盖基线部分）。
    if credential_data:
        from src.antigravity_device_profile import get_device_profile
        from src.converter.antigravity_system_prompt import resolve_pending_baseline

        inner = resolve_pending_baseline(
            inner,
            get_device_profile(credential_data, credential_key)["hub_version"],
        )

    # 移除 safetySettings（CLI 不发送）
    inner.pop("safetySettings", None)
    is_image_request = is_antigravity_image_request(model, inner)

    if not is_image_request:
        from src.antigravity_model_catalog import (
            UnknownAntigravityModelError,
            get_model_enum,
        )

        try:
            get_model_enum(model)
        except UnknownAntigravityModelError:
            if credential_key and credential_data:
                await _get_available_models_for_credential(
                    credential_name=credential_key,
                    credential_data=credential_data,
                )
            get_model_enum(model)

    # 获取/更新会话状态
    state = await _get_session_state(inner, model, credential_key)

    if not is_image_request:
        # Agent 请求沿用 CLI 会话字段；原生图片请求不携带这些字段。
        # 出站字段名必须是 camelCase 的 sessionId：2026-12-17 对 agy CLI 1.5.31
        # 的 TUI/ACP 实抓里，streamGenerateContent 的 request 内部均为
        # `"sessionId": "<int64 字符串>"`，没有 session_id。
        # 入站的 sessionId 是调用方的会话键，只用于本地会话复用，必须剔除——
        # wrap_cli_request 开头的 dict(gemini_request) 会把它原样带进来。
        inner.pop("sessionId", None)
        inner.pop("session_id", None)
        inner["sessionId"] = state.session_id
        inner["labels"] = _build_labels(model, state)

        # CLI 基线的 <user_information> 里有会话/数据目录占位，只有选号后
        # 才知道 cascade，故在此渲染掉；留字面量会显得不像官方客户端。
        instruction = inner.get("systemInstruction")
        if isinstance(instruction, dict):
            parts = instruction.get("parts")
            if isinstance(parts, list):
                for part in parts:
                    if not isinstance(part, dict):
                        continue
                    text = part.get("text")
                    if isinstance(text, str) and "{{" in text:
                        part["text"] = (
                            text.replace("{{CONVERSATION_ID}}", state.conversation_id)
                        )

        # generationConfig 默认值按模型目录补齐，对齐真实 agent 请求
        # （真实客户端恒发 maxOutputTokens + thinkingConfig；客户端已指定的保留）。
        from src.antigravity_model_catalog import get_model_info

        info = get_model_info(model) or {}
        gen_cfg = inner.setdefault("generationConfig", {})
        if isinstance(gen_cfg, dict):
            gen_cfg.setdefault("maxOutputTokens", info.get("max_output_tokens") or 65536)
            budget = info.get("thinking_budget")
            # 思考策略不是 auto 时，normalize 阶段已经按策略写好/清除了
            # thinkingConfig，这里不能再按目录默认值补回来。
            from src.claude_routing import key_thinking_policy
            if (
                key_thinking_policy() == "auto"
                and info.get("supports_thinking")
                and budget is not None
            ):
                gen_cfg.setdefault(
                    "thinkingConfig",
                    {"includeThoughts": True, "thinkingBudget": budget},
                )

    if is_image_request:
        # 对齐 agy hub 原生图片信封：request 内不带 model / responseModalities，
        # requestId 使用 image_gen/<ms>/<uuid>/<step>，而不是 agent/ 轨迹格式。
        inner.pop("model", None)
        gen_cfg = inner.get("generationConfig")
        if isinstance(gen_cfg, dict):
            gen_cfg = dict(gen_cfg)
            gen_cfg.pop("responseModalities", None)
            gen_cfg.pop("response_modalities", None)
            inner["generationConfig"] = gen_cfg
        request_id = (
            f"image_gen/{int(datetime.now(timezone.utc).timestamp() * 1000)}"
            f"/{uuid.uuid4()}/{state.step_index}"
        )
    else:
        request_id = _generate_request_id(state.conversation_id, state.trajectory_id, state.step_index)

    # agy CLI 1.5.31 实抓：TUI/ACP 的生成请求顶层 userAgent 恒为 antigravity，
    # request 内不带 metadata；即使 loadCodeAssist 返回 isWorkspaceUser=true 和
    # Gemini Business paidTier 也相同。jetski + metadata.ideType=JETSKI 只保留给
    # hub/IDE 通道的非 Gmail 账号（历史行为），避免把企业/教育邮箱的 CLI 请求
    # 改成和官方 CLI 不一致的形态。
    from src.utils import antigravity_channel

    if antigravity_channel() == "cli":
        user_agent = "antigravity"
    else:
        email = (user_email or "").strip().lower()
        is_gmail = not email or email.endswith(("@gmail.com", "@googlemail.com"))
        user_agent = "antigravity" if is_gmail else "jetski"
        if not is_gmail:
            inner["metadata"] = {"ideType": "JETSKI"}

    # 工具声明形态对齐（默认开启）：只重排顺序/统一大小写，不改工具名与参数语义。
    if inner.get("tools"):
        from config import get_antigravity_official_tool_alignment_enabled

        if await get_antigravity_official_tool_alignment_enabled():
            from src.converter.tool_alignment import align_tool_declarations

            inner["tools"] = align_tool_declarations(inner["tools"])

    payload = {
        "project": project_id,
        "requestId": request_id,
        "request": inner,
        "model": model,
        "userAgent": user_agent,
        "requestType": "image_gen" if is_image_request else "agent",
    }
    bind_capture_credential(credential_key, payload, credential_data, session_info={
        "source": "explicit" if gemini_request.get("sessionId") else "independent_request",
        "backend": state.allocation_backend, "key_ref": state.allocation_key_ref,
        "step": state.step_index,
    })
    return payload, request_id


def _model_enum_error_response(exc: UnknownAntigravityModelError) -> Response:
    return Response(
        content=json.dumps({
            "error": {
                "code": 400,
                "message": str(exc),
                "status": "INVALID_ARGUMENT",
            }
        }),
        status_code=400,
        media_type="application/json",
    )


def _upstream_trace_id(headers: Any) -> str:
    """从上游响应头提取 x-cloudaicompanion-trace-id（排障对齐官方抓包字段）。"""
    if not headers:
        return ""
    try:
        return headers.get("x-cloudaicompanion-trace-id", "") or ""
    except AttributeError:
        return ""


# ==================== 辅助函数 ====================


async def _note_relay_failure(current_file, headers, error_text: str) -> str:
    """记录一次侧车传输层失败并返回 tag（用于日志与面板留痕）。

    这类失败不进 ``error_codes``：上游没应答不是账号证据。但必须在设置页可见，
    否则一次连接抖动只能翻日志才能发现。
    """
    tag = relay_failure_tag(headers)
    # 上游/代理 URL 里可能带 user:pass，落库前统一脱敏。
    safe_reason = re.sub(r"(://[^:/@\s]+:)[^@\s]+@", r"\1***@", error_text or "")
    try:
        from src.storage_adapter import get_storage_adapter

        storage = await get_storage_adapter()
        recorder = getattr(storage, "record_antigravity_relay_failure", None)
        if recorder is not None:
            await recorder(
                current_file or "", tag or "unknown",
                safe_reason[:400], 502,
            )
    except Exception as exc:  # noqa: BLE001 - 留痕失败不能影响请求
        log.debug(f"记录传输层失败失败: {exc}")
    return tag


def build_antigravity_headers(
    access_token: str,
    *,
    image_request: bool = False,
    project_id: Optional[str] = None,
    version_override: Optional[str] = None,
    credential_data: Optional[Mapping[str, Any]] = None,
    credential_name: Optional[str] = None,
) -> Dict[str, str]:
    """构建 Antigravity CLI API 请求头。

    version_override 供版本探测等场景指定候选版本；默认使用动态生效版本。
    credential_data / credential_name 用于取该账号自己的设备画像（版本/CL/
    平台），保证同一账号 UA 永久稳定、账号之间互不相同。
    """
    from src.antigravity_device_profile import derive_locale
    from src.utils import get_antigravity_user_agent_for

    headers = {
        "User-Agent": get_antigravity_user_agent_for(
            credential_data,
            credential_name,
            version_override=version_override,
        ),
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "Accept-Encoding": "gzip",
        # 1.5.32 实抓：consumer / business 会话都带此头，服务端据此选择计费与
        # 配额端点。缺少该头时业务账号会被当作 consumer 处理。
        "X-Aicode-Account-Track": antigravity_account_track(credential_data),
    }
    # 有账号上下文时带上该账号稳定的语言偏好：整池同一个 Accept-Language
    # 是比 UA 更容易聚合的特征。探测类调用（无账号）保持原有头不变。
    if credential_data is not None or credential_name:
        from src.antigravity_device_profile import derive_locale, egress_country_for

        # 出口国家由健康巡检写入进程缓存；未观测到国家时回退账号哈希，
        # 与本次改动前完全一致。
        headers["Accept-Language"] = derive_locale(
            credential_name or "", egress_country_for(credential_name or "")
        )
    return headers


async def _business_generate_url(
    project_id: str,
    credential_data: Optional[Mapping[str, Any]],
    *,
    stream: bool,
) -> str:
    """BAIC GenerateContent 端点（1.5.32 业务账号路径）。"""
    base = (await get_antigravity_business_api_url()).rstrip("/")
    location = business_location(credential_data)
    method = "streamGenerateContent" if stream else "generateContent"
    url = (
        f"{base}/v1beta/projects/{quote(project_id, safe='')}"
        f"/locations/{quote(location, safe='')}:{method}"
    )
    if stream:
        url += "?alt=sse"
    return url


def _business_request_headers(
    access_token: str,
    credential_data: Optional[Mapping[str, Any]],
    credential_name: Optional[str],
    project_id: str,
    *,
    image_request: bool = False,
) -> Dict[str, str]:
    headers = build_antigravity_headers(
        access_token,
        image_request=image_request,
        project_id=project_id,
        credential_data=credential_data,
        credential_name=credential_name,
    )
    headers["X-Aicode-Account-Track"] = ACCOUNT_TRACK_BUSINESS
    headers["X-Goog-User-Project"] = project_id
    return headers


async def _build_generation_target(
    *,
    inner_request: Dict[str, Any],
    model_name: str,
    project_id: str,
    access_token: str,
    credential_data: Optional[Mapping[str, Any]],
    credential_key: Optional[str],
    stream: bool,
    image_request: bool = False,
) -> Tuple[str, Dict[str, str], Dict[str, Any], str]:
    """按账号轨道构建生成请求的 URL、请求头、请求体与 request_id。

    consumer 轨道保持原 ``/v1internal:*`` 信封；business 轨道转换为
    ``businessaicode.googleapis.com/v1beta`` 的 BAIC 请求。
    """
    if is_antigravity_business_credential(credential_data):
        cli_payload, request_id = await wrap_cli_request(
            inner_request,
            model_name,
            project_id,
            user_email=(credential_data or {}).get("user_email"),
            credential_key=credential_key,
            credential_data=credential_data,
        )
        payload = build_business_generate_payload(
            cli_payload.get("request", {}), model_name, credential_data
        )
        target_url = await _business_generate_url(
            project_id, credential_data, stream=stream
        )
        auth_headers = _business_request_headers(
            access_token,
            credential_data,
            credential_key,
            project_id,
            image_request=image_request,
        )
        auth_headers["X-Aicode-Request-Id"] = request_id
        return target_url, auth_headers, payload, request_id

    antigravity_url = (await get_antigravity_api_url()).rstrip("/")
    method = "streamGenerateContent" if stream else "generateContent"
    target_url = f"{antigravity_url}/v1internal:{method}"
    if stream:
        target_url += "?alt=sse"
    auth_headers = build_antigravity_headers(
        access_token,
        image_request=image_request,
        project_id=project_id,
        credential_data=credential_data,
        credential_name=credential_key,
    )
    wrap_kwargs = {
        "user_email": (credential_data or {}).get("user_email"),
        "credential_key": credential_key,
    }
    # 图片路径历史上不向 wrap_cli_request 传 credential_data；保持该调用形状，
    # 避免无关的账号设备画像/融合逻辑进入图片信封（业务账号除外）。
    if not image_request:
        wrap_kwargs["credential_data"] = credential_data
    payload, request_id = await wrap_cli_request(
        inner_request, model_name, project_id, **wrap_kwargs
    )
    return target_url, auth_headers, payload, request_id



def build_dynamic_image_model_candidates(model_name: str) -> List[str]:
    """Return same-tier image aliases, preserving the requested model first."""
    normalized = (model_name or "").strip().lower()
    families = (
        ("gemini-3.1-pro-image", "gemini-3-pro-image"),
        ("gemini-3.1-flash-image", "gemini-3-flash-image"),
    )
    for family in families:
        if normalized not in family:
            continue
        return [normalized, *(candidate for candidate in family if candidate != normalized)]
    return [normalized] if normalized else []


def _prune_image_model_cache(now: float, *, reserve_entries: int = 0) -> None:
    expired = [
        cache_key
        for cache_key, (cached_at, _) in _image_available_models_cache.items()
        if now - cached_at >= IMAGE_MODEL_CACHE_TTL_SECONDS
    ]
    for cache_key in expired:
        _image_available_models_cache.pop(cache_key, None)

    allowed_entries = max(MAX_IMAGE_MODEL_CACHE_ENTRIES - reserve_entries, 0)
    overflow = len(_image_available_models_cache) - allowed_entries
    if overflow <= 0:
        return
    oldest = sorted(
        _image_available_models_cache.items(), key=lambda item: item[1][0]
    )
    for cache_key, _ in oldest[:overflow]:
        _image_available_models_cache.pop(cache_key, None)


async def _post_image_request(
    path: str,
    *,
    headers: Dict[str, str],
    json_body: Dict[str, Any],
    proxy_url: Any,
    timeout: float,
):
    """Send an image request to the same configured host used by native AGY."""
    host = (await get_antigravity_api_url()).rstrip("/")
    response = await post_async(
        url=f"{host}{path}",
        json=json_body,
        headers=headers,
        proxy_url=proxy_url,
        transport="antigravity",
        timeout=timeout,
    )
    return response, host


async def _get_available_models_for_credential(
    *,
    credential_name: str,
    credential_data: Dict[str, Any],
) -> Set[str]:
    """Fetch and briefly cache the model IDs exposed to one account."""
    now = time.monotonic()
    project_id = credential_data.get("project_id") or ""
    cache_key = f"{credential_name}:{project_id}"
    _prune_image_model_cache(now)
    cached = _image_available_models_cache.get(cache_key)
    if cached and now - cached[0] < IMAGE_MODEL_CACHE_TTL_SECONDS:
        return set(cached[1])

    if is_antigravity_business_credential(credential_data):
        # 业务账号不请求 consumer 的 fetchAvailableModels；使用已核验的
        # 静态/热更新目录作为可用模型集合。
        from src.antigravity_model_catalog import get_model_ids

        available = {str(model_id).strip().lower() for model_id in get_model_ids()}
        _prune_image_model_cache(now, reserve_entries=1)
        _image_available_models_cache[cache_key] = (now, available)
        return available

    access_token = credential_data.get("access_token") or credential_data.get("token")
    if not access_token:
        return set()

    request_headers = build_antigravity_headers(
        access_token,
        image_request=True,
        project_id=project_id,
        credential_data=credential_data,
        credential_name=credential_name,
    )
    proxy_url = get_effective_proxy_url(credential_data)
    response, _ = await _post_image_request(
        "/v1internal:fetchAvailableModels",
        headers=request_headers,
        json_body={"project": project_id} if project_id else {},
        proxy_url=proxy_url,
        timeout=30.0,
    )
    if response.status_code != 200:
        return set()
    payload = _safe_response_json(response) or {}
    models = payload.get("models")
    if not isinstance(models, dict):
        return set()
    from src.antigravity_model_catalog import update_from_catalog
    from src.antigravity_quota_guard import update_quota_snapshot

    update_from_catalog(models)
    update_quota_snapshot(credential_name, models)
    available = {
        str(model_id).strip().lower()
        for model_id in models.keys()
        if str(model_id).strip()
    }
    _prune_image_model_cache(now, reserve_entries=1)
    _image_available_models_cache[cache_key] = (now, available)
    return available


async def resolve_dynamic_image_model_for_credential(
    *,
    credential_name: str,
    credential_data: Dict[str, Any],
    requested_model: str,
) -> str:
    """Resolve version drift for an image model without crossing Pro/Flash tiers."""
    candidates = build_dynamic_image_model_candidates(requested_model)
    if len(candidates) <= 1:
        return requested_model
    try:
        available = await _get_available_models_for_credential(
            credential_name=credential_name,
            credential_data=credential_data,
        )
    except Exception as exc:
        log.warning(
            "[ANTIGRAVITY IMAGE] dynamic model lookup failed: "
            f"credential={credential_name}, error={type(exc).__name__}"
        )
        return requested_model
    for candidate in candidates:
        if candidate in available:
            if candidate != requested_model.lower():
                log.info(
                    "[ANTIGRAVITY IMAGE] dynamic model rewrite: "
                    f"credential={credential_name}, {requested_model} -> {candidate}"
                )
            return candidate
    return requested_model


def is_image_model_capacity_exhausted(status_code: int, error_text: str) -> bool:
    """Identify model-global capacity exhaustion without blaming one account.

    文本与图片共用同一个上游语义（MODEL_CAPACITY_EXHAUSTED），这里保留旧名，
    实际判定统一走 ``is_model_capacity_exhausted``。
    """
    return is_model_capacity_exhausted(status_code, error_text)


def _image_capacity_retry_delay_seconds(response: Any) -> float:
    """Read google.rpc.RetryInfo while bounding one request's wait time."""
    payload = _safe_response_json(response) or {}
    error = payload.get("error") if isinstance(payload, dict) else None
    details = error.get("details") if isinstance(error, dict) else None
    if isinstance(details, list):
        for detail in details:
            if not isinstance(detail, dict):
                continue
            detail_type = str(detail.get("@type") or "")
            if not detail_type.endswith("google.rpc.RetryInfo"):
                continue
            raw_delay = detail.get("retryDelay")
            if isinstance(raw_delay, (int, float)):
                delay = float(raw_delay)
            elif isinstance(raw_delay, str) and raw_delay.endswith("s"):
                try:
                    delay = float(raw_delay[:-1])
                except ValueError:
                    continue
            else:
                continue
            return min(
                max(delay, 0.0),
                IMAGE_CAPACITY_MAX_RETRY_DELAY_SECONDS,
            )
    return IMAGE_CAPACITY_DEFAULT_RETRY_DELAY_SECONDS


# 换号候选在本地准入被拒（养号预算/槽位）后，最多再补选几个候选。
# 超过这个数就直接透传上游错误，避免把一次请求拖成几十秒的自旋。
_MAX_ALTERNATE_RESELECTS = 2


def _should_retry_same_account(
    *,
    requested: bool,
    already_retried: bool,
    retry_enabled: bool,
    attempt: int,
    max_retries: int,
) -> bool:
    """本次上游失败是否值得「原号再试一次」。

    ``requested`` 由调用方结合 503 分类给出：只有模型级容量为 True，且必须还没
    换过号——换过的号在同一个容量窗口里同样是 503，再补一次只多一次往返。
    这里再压一层预算：每个请求最多一次。线上实测 536 次容量 503 分布在 536 个
    请求上，没有请求撞到第二次，第二次之后的尝试救不回任何人。
    重试不 sleep：下一次尝试的命中率和几秒后一样高，等待只增加延迟。
    """
    if not requested or already_retried:
        return False
    if not retry_enabled or attempt >= max_retries:
        return False
    return True


async def _record_image_account_outcome(
    credential_name: str,
    *,
    success: bool = False,
    capacity_failure: bool = False,
    latency_seconds: Optional[float] = None,
) -> None:
    """Support both the async singleton proxy and direct test/manager instances."""
    result = credential_manager.record_image_account_outcome(
        credential_name,
        success=success,
        capacity_failure=capacity_failure,
        latency_seconds=latency_seconds,
    )
    if inspect.isawaitable(result):
        await result


def get_effective_proxy_url(credential_data: Dict[str, Any]):
    """Resolve inherit/custom/direct without exposing proxy credentials in logs."""
    mode = credential_data.get("proxy_mode", "inherit") or "inherit"
    if mode == "direct":
        return None
    if mode in {"custom", "group"}:
        return credential_data.get("proxy_url") or None
    return ...


def _is_retryable_status(status_code: int, disable_error_codes: List[int]) -> bool:
    """统一判断是否属于可重试状态码。"""
    return status_code in (429, 503) or status_code in disable_error_codes


def _safe_response_json(response: Any) -> Optional[Dict[str, Any]]:
    try:
        data = response.json()
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _credential_slot_backpressure_response(
    error: Exception | None = None,
) -> Response:
    usage_limited = isinstance(error, AccountUsageLimitReached)
    # 全池闸门会带一个按令牌补充速度算出的真实等待时间；恒为 1 秒会让批量
    # 客户端热重试，在极端负载下把池子打穿。
    retry_after = getattr(error, "retry_after", None)
    response = Response(
        content=json.dumps(
            {
                "error": {
                    "code": 429,
                    "message": (
                        f"{error}; retry later."
                        if usage_limited else "Gateway account capacity is busy; retry later."
                    ),
                    "status": "RESOURCE_EXHAUSTED",
                }
            }
        ),
        status_code=429,
        media_type="application/json",
        headers={"Retry-After": str(retry_after if retry_after else (error.retry_after if usage_limited else 1))},
    )
    response.rate_limit = getattr(error, "rate_limit", RateLimit("gateway", "capacity_busy"))
    return response


def _selection_usage_rejection() -> Response | None:
    from src.rate_limits import selection_usage_resume_at
    resume_at = selection_usage_resume_at.get()
    if resume_at:
        return _credential_slot_backpressure_response(
            AccountUsageLimitReached(max(1, resume_at - int(time.time())))
        )
    return None


def _account_pool_429() -> Response:
    from src.rate_limits import selection_retry_at
    response = _selection_usage_rejection()
    if response is None:
        response = Response(content=json.dumps({"error": "当前无可用凭证"}), status_code=429,
                            media_type="application/json")
        response.rate_limit = RateLimit("gateway", "account_pool_unavailable")
    if retry_at := selection_retry_at.get():
        response.headers["Retry-After"] = str(max(1, math.ceil(retry_at - time.time())))
    return response


def _annotate_upstream_error(
    response: Response,
    error_body: str,
    *,
    request_id: str,
    credential_name: str,
    model: str,
    upstream_request: dict[str, Any],
    image_request: bool = False,
) -> None:
    """将错误响应绑定到产生它的请求，避免未发送的备选账号覆盖结算归属。"""
    if response.status_code == 429:
        response.rate_limit = upstream_rate_limit(error_body)
    elif image_request:
        return
    response.billing_attempt = {
        "request_id": request_id, "credential_name": credential_name,
        "model": model, "upstream_request": upstream_request,
    }


def _billing_response_fields(response, status_code, request_id, credential_name, model, upstream_request):
    fields = {
        "request_id": request_id, "credential_name": credential_name, "model": model,
        "upstream_request": upstream_request,
        "status_code": response.status_code if response is not None else status_code,
    }
    fields.update(getattr(response, "billing_attempt", {}))
    if fields["status_code"] == 429 and (attribution := getattr(response, "rate_limit", None)) is not None:
        fields["rate_limit"] = attribution
    return fields


def _alternate_first_output_timeout() -> Response:
    return Response(
        content=json.dumps({"error": "换号重试等待上游首次响应超时"}),
        status_code=504,
        media_type="application/json",
    )


def _upstream_403_to_503(response: Any) -> Any:
    """上游 403 返回给客户端时改写为 503（响应体保留）。

    Claude Code 等客户端收到 403 会触发重新登录流程；上游 Antigravity 的
    403 多为凭证级问题（额度/地区/验证），对客户端而言是临时性服务不可用，
    因此只在最终出口处改写状态码，不触碰响应体。
    """
    if not isinstance(response, Response) or response.status_code != 403:
        return response
    return Response(
        content=response.body,
        status_code=503,
        headers=dict(response.headers),
        media_type=response.media_type,
    )


# 一次请求内同一账号因地区拒绝最多换几个出口 IP：覆盖「连续几个组内节点都不可用」
_REGION_REBIND_LIMIT = 2

# 模型冷却默认秒数；VALIDATION_REQUIRED 是账号级临时验证，冷却更长
MODEL_FORBIDDEN_COOLDOWN_SECONDS = 300
VALIDATION_REQUIRED_COOLDOWN_SECONDS = 600


async def _handle_antigravity_403(
    *,
    credential_name: str,
    credential_data: Dict[str, Any],
    model_name: str,
    error_text: str,
) -> Antigravity403HandlingResult:
    """Record the 403 category and enforce the configured status-code policy."""
    health = await credential_manager.get_antigravity_account_health(
        credential_name
    )
    decision = classify_antigravity_403(
        error_text, account_health=health
    )
    timestamp = time.time()
    updates: Dict[str, Any] = {
        "last_403_category": decision.category,
        "last_403_reason": (error_text or "")[:1000],
        "last_403_at": timestamp,
    }
    # 首次 403 单独留档：last_403_at 会被后续健康检查覆盖。
    if not (health or {}).get("first_403_at"):
        updates["first_403_at"] = timestamp
    if decision.category == "geo_blocked":
        updates["eligibility_status"] = "geo_blocked"
        updates["eligibility_reason"] = (error_text or "")[:1000]
        updates["eligibility_checked_at"] = timestamp
    elif decision.category == "validation_required":
        # 账号待验证：只记录，不标记为封禁
        updates["eligibility_status"] = "validation_required"
        updates["eligibility_reason"] = (error_text or "")[:1000]
        updates["eligibility_checked_at"] = timestamp
    elif decision.category == "proxy_drift":
        updates["binding_status"] = "proxy_drift"
    elif decision.category == "proxy_failed":
        updates["binding_status"] = "proxy_failed"
    elif decision.category == "account_forbidden":
        updates["eligibility_status"] = "account_blocked"
        updates["eligibility_reason"] = (error_text or "")[:1000]
        updates["eligibility_checked_at"] = timestamp
    await credential_manager.update_antigravity_account_health(
        credential_name, **updates
    )
    if decision.category == "account_forbidden":
        note_dynamic_warmup_outcome(credential_name, "forbidden")
    elif decision.category in {
        "validation_required",
        "proxy_drift",
        "proxy_failed",
    }:
        note_dynamic_warmup_outcome(credential_name, "paused")
    # 地区拒绝保留绑定并向调用方返回原始拒绝。

    # 绑定故障和地区拒绝本身都不证明账号已被禁用。
    # 只有明确的账号级拒绝（或无法归类的 403 且配置要求封禁）才禁用账号。
    account_level_denial = decision.disable_account or decision.category == "unknown_403"
    disable_account = bool(
        decision.tos_violation
        or (account_level_denial and await check_should_auto_ban(403))
    )

    if decision.category == "validation_required":
        return Antigravity403HandlingResult(
            decision,
            should_retry=False,
            cooldown_until=timestamp + VALIDATION_REQUIRED_COOLDOWN_SECONDS,
            disable_account=disable_account,
        )

    if decision.cooldown_model:
        return Antigravity403HandlingResult(
            decision,
            should_retry=False,
            cooldown_until=timestamp + MODEL_FORBIDDEN_COOLDOWN_SECONDS,
            disable_account=disable_account,
        )

    return Antigravity403HandlingResult(
        decision,
        should_retry=False,
        rebind_retry=bool(decision.retry_after_rebind),
        disable_account=disable_account,
    )


async def _retry_same_account_on_new_egress(
    credential_name: str,
    credential_data: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """修复代理绑定故障后，返回刷新后的凭证数据。

    只对组绑定生效。换绑失败（组内无空闲节点、自定义代理、固定 IP）返回 None，
    调用方按原有失败路径处理，账号不会被静默丢弃。
    """
    rotate = getattr(credential_manager, "rotate_antigravity_egress", None)
    reload_credential = getattr(
        credential_manager, "reload_antigravity_credential", None
    )
    if rotate is None or reload_credential is None:
        return None
    try:
        rotated = await rotate(credential_name)
    except Exception as exc:  # noqa: BLE001 - rotation must not break the retry path
        log.warning(
            "[ANTIGRAVITY REGION] egress rotation failed: "
            f"credential={credential_name}, error={type(exc).__name__}: {exc}"
        )
        return None
    if rotated is None:
        return None
    try:
        fresh = await reload_credential(credential_name)
    except Exception as exc:  # noqa: BLE001 - keep the original failure path intact
        log.warning(
            "[ANTIGRAVITY REGION] credential reload failed: "
            f"credential={credential_name}, error={type(exc).__name__}: {exc}"
        )
        return None
    if not fresh or not (fresh.get("access_token") or fresh.get("token")):
        return None
    return fresh


async def _alert_all_accounts_unavailable_if_needed(
    model_name: str,
    attempted_credentials: Optional[set[str]] = None,
) -> bool:
    """Send DingTalk alert without allowing notification failures to affect API responses."""
    try:
        credential_states = await credential_manager.get_creds_status(mode="antigravity")
        if not credential_states:
            log.warning("[DINGTALK] skipped all-account alert: credential snapshot is empty")
            return False
        if not all_accounts_are_unavailable(
            credential_states,
            model_name,
            attempted_credentials or set(),
        ):
            return False
        return await send_all_accounts_unavailable_alert(
            model_name=model_name,
            credential_states=credential_states,
        )
    except Exception as exc:
        log.warning(
            f"[DINGTALK] failed to evaluate all-account alert: {type(exc).__name__}"
        )
        return False


async def _switch_credential_for_retry(
    *,
    next_cred_task: Optional[asyncio.Task],
    retry_interval: float,
    refresh_credential_fast: Callable[[], Any],
    apply_cred_result: Callable[..., Any],
    log_prefix: str,
    stop_when_unavailable: bool = False,
) -> Tuple[bool, Optional[asyncio.Task]]:
    """优先使用预热凭证，失败后退回同步刷新。"""
    if next_cred_task is not None:
        try:
            cred_result = await next_cred_task
            next_cred_task = None
            if cred_result and await apply_cred_result(cred_result):
                await asyncio.sleep(retry_interval)
                return True, next_cred_task
            if stop_when_unavailable:
                return False, next_cred_task
        except Exception as e:
            log.warning(f"{log_prefix} 预热凭证任务失败: {e}")
            next_cred_task = None

    if stop_when_unavailable:
        if await refresh_credential_fast():
            await asyncio.sleep(retry_interval)
            return True, next_cred_task
        return False, next_cred_task

    await asyncio.sleep(retry_interval)
    if await refresh_credential_fast():
        return True, next_cred_task

    return False, next_cred_task


async def _resolve_credential_project(
    credential_name: str,
    credential_data: Dict[str, Any],
    *,
    tag: str = "ANTIGRAVITY",
) -> str:
    """确保凭证有可用 project_id；缺失时按 loadCodeAssist → onboardUser 补齐。

    project_id 是 OAuth 授权时写进凭证的静态字段，运行时不刷新。过去缺失就直接
    放弃该账号（面板显示「备选账号 未发送」），现在先尝试补齐一次，补不上再放弃。
    """
    from src.antigravity_project_backfill import resolve_project_id

    existing = str(credential_data.get("project_id") or "").strip()
    if existing and str(credential_data.get("project_source") or "") != "default":
        return existing

    try:
        project_id = await resolve_project_id(credential_name, credential_data)
    except Exception as exc:  # noqa: BLE001 - 补齐是尽力而为，不影响主流程
        log.warning(
            f"[{tag}] 补齐 project_id 异常: {credential_name}, "
            f"{type(exc).__name__}: {exc}"
        )
        return ""
    if project_id:
        log.info(f"[{tag}] 已为 {credential_name} 补齐 project_id: {project_id}")
    return project_id or ""


async def _text_credential_is_available(credential_name: str, model_name: str) -> bool:
    """复查预选凭证：等待节奏/并发槽位后，可能已被其它请求标记冷却。"""
    from src.storage_adapter import get_storage_adapter

    try:
        storage = await get_storage_adapter()
        state = await storage.get_credential_state(credential_name, mode="antigravity")
        if not state or state.get("disabled"):
            return False
        cooldown = (state.get("model_cooldowns") or {}).get(model_name)
        return cooldown is None or float(cooldown) <= time.time()
    except Exception as exc:
        # 无法确认冷却状态时不向上游盲发，也不走网络异常重试分支。
        log.warning(f"[ANTIGRAVITY] 无法复查凭证冷却: {credential_name}, {type(exc).__name__}")
        return False


def _is_quota_exhausted_429(status_code: int, error_body: Optional[str]) -> bool:
    """判断是否为「配额耗尽」型 429（区别于瞬时限流）。

    配额耗尽特征：ErrorInfo reason=QUOTA_EXHAUSTED、携带 quotaResetTimeStamp/
    quotaResetDelay、RESOURCE_EXHAUSTED 配额消息，或 credits 余额不足标记。
    瞬时限流（无这些特征的 429）不算，仍走短冷却换号重试。
    """
    if status_code != 429 or not error_body:
        return False
    return any(
        marker in error_body
        for marker in (
            "QUOTA_EXHAUSTED",
            "quotaResetTimeStamp",
            "quotaResetDelay",
            "Resource has been exhausted",
            CREDITS_EXHAUSTED_MARKER,
        )
    )


def _next_fallback_model(chain: List[str], current_model: str) -> Optional[str]:
    """当前模型在降级链中时返回链上下一个模型，否则返回 None。"""
    from src.claude_routing import key_allowed_model
    if key_allowed_model() or not chain:
        return None
    try:
        index = chain.index(current_model)
    except ValueError:
        return None
    if index + 1 < len(chain):
        return chain[index + 1]
    return None


class CapacityFallbackRequired(Exception):
    """模型级容量 503：本模型在这个窗口里换号也不会成功，改投降级链的下一个模型。

    异常带着那次 503 响应一起抛出：链尾或降级目标同样被拒时，由外层用它把上游
    错误原样交回客户端（含 Retry-After）。
    """

    def __init__(self, model: str, next_model: str, response: Response, reason: str = REASON_CAPACITY_503):
        super().__init__(f"{model} {reason}，降级到 {next_model}")
        self.model = model
        self.next_model = next_model
        self.response = response
        self.reason = reason


# Older Gemini text models share a short budget across account retries. Gemini 4
# keeps a separate 60s allowance; it does not inherit the older models' deadline.
FAST_GEMINI_FIRST_OUTPUT_SECONDS = 15.0
GEMINI4_REQUEST_TIMEOUT_SECONDS = 60.0


def _fast_fallback_target(model, chain):
    if model.startswith(("gemini-2.5-", "gemini-3.1-")):
        return _next_fallback_model(chain, model)
    return None


def _text_first_output_budget(model, chain, seconds):
    if model.startswith("gemini-4-"):
        return FirstOutputBudget(GEMINI4_REQUEST_TIMEOUT_SECONDS)
    if not seconds or not _next_fallback_model(chain, model):
        return None
    if _fast_fallback_target(model, chain):
        seconds = min(seconds, FAST_GEMINI_FIRST_OUTPUT_SECONDS)
    target = _fast_fallback_target(model, chain)
    budget = FirstOutputBudget(seconds, wait_for_error_body=bool(target))
    if target:
        budget.observer = current_observation.get()
        budget.model, budget.target = model, target
    return budget


def _fast_error_fallback(model, chain, response, reason):
    target = _fast_fallback_target(model, chain)
    if target:
        raise CapacityFallbackRequired(model, target, response, reason)


async def _record_late_transport_failure(credential_name, model, error):
    # A missing upstream response is not evidence of an account-level 5xx.
    log.warning(f"[LATE RESPONSE] no response: account={credential_name}, model={model}, error={type(error).__name__}")


async def _record_late_outcome(credential_name, model, response, elapsed):
    """Persist a real late result without billing, replaying, or sending it."""
    code = response.status_code
    log.info(f"[LATE RESPONSE] result: account={credential_name}, model={model}, status={code}, seconds={elapsed:.3f}")
    if code == 200:
        # Do not let an old success erase newer bans, errors or active cooldowns.
        await credential_manager.record_api_call_result(
            credential_name, True, mode="antigravity", model_name=model,
            upstream_seconds=elapsed, record_error_state=False,
        )
        note_dynamic_warmup_outcome(credential_name, "success")
        return
    body = getattr(response, "content", getattr(response, "body", b""))
    error_text = body.decode("utf-8", errors="replace") if isinstance(body, bytes) else str(body)
    relay = is_relay_transport_failure(getattr(response, "headers", None), error_text)
    disposition = await decide_failure(code, error_text, relay_failure=relay)
    if code == 403:
        classified = classify_antigravity_403(error_text)
        disposition = decide(code, error_text, forbidden_category=classified.category)
    await apply_action(credential_manager, credential_name, disposition)
    if disposition.demote_round_robin:
        await _demote_capacity_account(credential_name)
        record_capacity_window(model, disposition.upstream_delay_seconds)
        if disposition.upstream_model:
            record_capacity_window(disposition.upstream_model, disposition.upstream_delay_seconds)
    cooldown = None
    if code == 429 or disposition.model_cooldown:
        cooldown = await _resolve_error_cooldown(code, error_text, credential_name, headers=getattr(response, "headers", None))
    await record_api_call_error(
        credential_manager, credential_name, code, cooldown, mode="antigravity",
        model_name=model, error_message=error_text, upstream_seconds=elapsed,
        record_error_state=disposition.record_error_state,
    )


def _first_output_timeout_response():
    return Response(
        json.dumps({"error": "等待上游首次响应超时"}),
        status_code=504, media_type="application/json",
    )


def _apply_upstream_retry_after(
    response: Optional[Response], delay: Optional[float]
) -> Optional[Response]:
    """把上游 RetryInfo 的秒数落成 Retry-After 头，避免客户端立刻重打。

    上游 503 的等待时间在正文的 RetryInfo 里，不在响应头上；不转换的话客户端
    SDK 会把 503 当成「立即可重试」，在同一个容量窗口里打循环。
    """
    if response is None or delay is None:
        return response
    headers = getattr(response, "headers", None)
    if headers is None:
        return response
    try:
        if any(str(key).lower() == "retry-after" for key in headers.keys()):
            return response
        headers["Retry-After"] = str(max(1, math.ceil(float(delay))))
    except (TypeError, ValueError, AttributeError):
        return response
    return response


def _skip_capacity_window(model_name: str, chain: List[str], trace=None) -> str:
    """入口熔断：模型还在容量窗口里且有降级目标时，直接改用链上下一个模型。

    没有降级链时保持原样：容量窗口只是「大概率被拒」，同一窗口里仍有成功请求，
    提前拒绝反而会放大失败面。
    """
    seen = {model_name}
    current = model_name
    while True:
        remaining = capacity_window_remaining(current)
        if remaining <= 0:
            return current
        next_model = _next_fallback_model(chain, current)
        if next_model is None or next_model in seen:
            return current
        if should_log_skip(current):
            log.warning(
                f"[ANTIGRAVITY] {current} 处于模型级容量窗口（剩余 {remaining:.0f}s），"
                f"直接改投 {next_model}"
            )
        if trace is not None:
            trace.record(REASON_CAPACITY_WINDOW, current, next_model)
        seen.add(next_model)
        current = next_model


async def _select_text_credential(model_name, chain=None, trace=None):
    """Try the configured suffix in order, retaining the earliest known recovery."""
    from src.rate_limits import selection_retry_at, selection_usage_resume_at
    from src.request_timing import database_timing_scope, measure_phase

    earliest = None
    while True:
        with measure_phase("credential_lookup"), database_timing_scope("credential"):
            result = await credential_manager.get_valid_credential(
                mode="antigravity", model_name=model_name
            )
        if result:
            return model_name, result

        # 冷却恢复不在这里同步探测：选号路径必须保持"只读存储、不额外等待上游"
        # 的语义（deadline 计算依赖同一次 claim 的观测）。恢复由后台低频对账
        # （antigravity_quota_sweep，每账号 1 小时租约）和面板额度查询负责。
        usage = selection_usage_resume_at.get()
        deadline = selection_retry_at.get() or usage
        if deadline and (earliest is None or deadline < earliest[0]):
            earliest = deadline, usage, model_name

        if chain is None:
            chain = await get_antigravity_model_fallback_chain()
        next_model = _next_fallback_model(chain, model_name)
        if next_model is None:
            break
        if trace is not None:
            trace.record(REASON_NO_CREDENTIAL, model_name, next_model)
        log.warning(f"[ANTIGRAVITY] 模型 {model_name} 无可用凭证，尝试 {next_model}")
        model_name = next_model

    if earliest is not None:
        deadline, usage, model_name = earliest
        selection_retry_at.set(deadline)
        selection_usage_resume_at.set(usage)
    return model_name, None


# ==================== 新的流式和非流式请求函数 ====================

async def _stream_request_inner(
    body: Dict[str, Any],
    native: bool = False,
    headers: Optional[Dict[str, str]] = None,
    api_key_id: str = "env",
    lease_tracker=None,
    request_model: Optional[str] = None,
    *,
    fallback_settings: tuple[list[str], int],
    gateway_started: float,
    model_fallback_trace: Optional[ModelFallbackTrace] = None,
):
    """
    流式请求函数

    Args:
        body: 请求体
        native: 是否返回原生bytes流，False则返回str流
        headers: 额外的请求头

    Yields:
        Response对象（错误时）或 bytes流/str流（成功时）
    """
    model_name = body.get("model", "")
    original_model = request_model or model_name  # Preserve the pre-normalization client model.
    inner_request = body.get("request", body)
    image_request = is_antigravity_image_request(model_name, inner_request)
    from src.request_timing import mark_stage
    mark_stage("api_started")
    chain, seconds = fallback_settings
    next_model = None

    # 1. 获取有效凭证
    if image_request:
        cred_result = await credential_manager.get_valid_credential(
            mode="antigravity", model_name=model_name, image_request=True
        )
    else:
        # 该模型还在容量窗口里就不要再去撞：有降级链就入口改投下一跳。
        model_name = _skip_capacity_window(model_name, chain, model_fallback_trace)
        selected_model, cred_result = await _select_text_credential(model_name, chain, model_fallback_trace)
        model_name = selected_model
        next_model = _next_fallback_model(chain, model_name) if seconds else None

    if not cred_result:
        # 文本号池暂时不可用返回429，图片保留原有语义。
        log.error("[ANTIGRAVITY STREAM] 当前无可用凭证")
        await _alert_all_accounts_unavailable_if_needed(model_name)
        if image_request and _selection_usage_rejection() is None:
            yield Response(content=json.dumps({"error": "当前无可用凭证"}), status_code=500,
                           media_type="application/json")
        else:
            from src.call_monitor import record_gateway_rejection
            response = _account_pool_429()
            await record_gateway_rejection(
                response.rate_limit, api_key_id=api_key_id, model=model_name,
                request_model=request_model or body.get("model", ""),
                model_fallback=model_fallback_trace.snapshot() if model_fallback_trace is not None else None,
                gateway_seconds=time.monotonic() - gateway_started,
            )
            yield response
        return

    current_file, credential_data = cred_result
    if lease_tracker is not None:
        await lease_tracker.activate(
            current_file, credential_data.pop("_image_lease_id", None)
        )
    access_token = credential_data.get("access_token") or credential_data.get("token")
    project_id = str(credential_data.get("project_id") or "").strip()
    proxy_url = get_effective_proxy_url(credential_data)

    if not access_token:
        log.error(f"[ANTIGRAVITY STREAM] No access token in credential: {current_file}")
        await _alert_all_accounts_unavailable_if_needed(
            model_name, {current_file}
        )
        yield Response(
            content=json.dumps({"error": "凭证中没有访问令牌"}),
            status_code=500,
            media_type="application/json"
        )
        return

    if not project_id:
        project_id = await _resolve_credential_project(
            current_file, credential_data, tag="ANTIGRAVITY STREAM"
        )
        if not project_id:
            log.error(
                f"[ANTIGRAVITY STREAM] 凭证缺少 project_id 且自动补齐失败: {current_file}"
            )
            await _alert_all_accounts_unavailable_if_needed(model_name, {current_file})
            yield Response(
                content=json.dumps({"error": "凭证缺少 project_id，且自动补齐失败"}),
                status_code=500,
                media_type="application/json",
            )
            return

    # 2. 构建URL、请求头与请求体（按账号轨道选择 consumer / business）
    target_url, auth_headers, final_payload, request_id = await _build_generation_target(
        inner_request=inner_request,
        model_name=model_name,
        project_id=project_id,
        access_token=access_token,
        credential_data=credential_data,
        credential_key=current_file,
        stream=True,
        image_request=image_request,
    )
    if headers:
        auth_headers.update(headers)

    # 3. 调用stream_post_async进行请求
    retry_config = await get_retry_config()
    max_retries = retry_config["max_retries"]
    retry_interval = retry_config["retry_interval"]

    DISABLE_ERROR_CODES = await get_auto_ban_error_codes()  # 禁用凭证的错误码
    last_error_response = None  # 记录最后一次的错误响应
    next_cred_task = None  # 预热的下一个凭证任务
    attempted_credentials: set[str] = set()
    rate_limited_credentials: set[str] = set()  # 当前模型上429失败或发送前已冷却的凭证
    region_rebinds: Dict[str, int] = {}  # 同一请求内每个账号已为地区拒绝换过的出口 IP 数
    usage_metadata = None
    upstream_model = None  # 上游响应 modelVersion：真实执行模型（归一后的物理模型）
    usage_remainder = ""
    billing_recorded = False

    def consume_usage_chunk(chunk: Any) -> bool:
        """Parse only complete SSE lines; retain at most one small partial line."""
        nonlocal usage_metadata, upstream_model, usage_remainder
        if isinstance(chunk, bytes):
            text = chunk.decode("utf-8", errors="ignore")
        elif isinstance(chunk, str):
            text = chunk
        else:
            return False
        if native:
            text = usage_remainder + text
            lines = text.split("\n")
            usage_remainder = lines.pop()[-1_048_576:]
        else:
            lines = [text]
        done = False
        for line in lines:
            raw = line[5:].strip() if line.startswith("data:") else ""
            if raw == "[DONE]":
                done = True
                continue
            if not raw:
                continue
            try:
                payload = json.loads(raw)
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
            usage_metadata = extract_usage_metadata(payload) or usage_metadata
            upstream_model = extract_model_version(payload) or upstream_model
        return done

    async def record_billing_once(success: bool, status_code: Optional[int] = None, *, response=None):
        if is_detached():
            return
        nonlocal billing_recorded
        if billing_recorded:
            return
        billing_recorded = True
        try:
            mark_stage("recorder_lookup")
            recorder = await get_billing_recorder()
            fallback_summary = (
                model_fallback_trace.snapshot() if model_fallback_trace is not None else None
            )
            await recorder.record(
                **_billing_response_fields(response, status_code, request_id, current_file, model_name, final_payload),
                **({"text_account_retry": retry_trace.snapshot()} if retry_trace else {}),
                **({"model_fallback": fallback_summary} if fallback_summary else {}),
                usage_metadata=usage_metadata, success=success, api_key_id=api_key_id,
                task_type="image" if image_request else "chat",
                gateway_seconds=time.monotonic() - gateway_started,
                upstream_model=upstream_model,
                request_model=original_model,
            )
        except Exception as exc:
            log.warning(f"[BILLING] failed to record stream request: {type(exc).__name__}")

    async def refresh_credential_fast():
        nonlocal current_file, credential_data, access_token, auth_headers, project_id, final_payload, proxy_url, request_id, target_url
        if lease_tracker is not None:
            await lease_tracker.release()
        cred_result = await credential_manager.get_valid_credential(
            mode="antigravity", model_name=model_name, image_request=image_request,
            exclude_filenames=set(rate_limited_credentials),
        )
        if not cred_result:
            return None
        new_file, new_data = cred_result
        if lease_tracker is not None:
            await lease_tracker.activate(
                new_file, new_data.pop("_image_lease_id", None)
            )
        if new_file in rate_limited_credentials:
            if lease_tracker is not None:
                await lease_tracker.release()
            return None
        new_access_token = new_data.get("access_token") or new_data.get("token")
        new_project_id = str(new_data.get("project_id") or "").strip()
        if not new_access_token:
            if lease_tracker is not None:
                await lease_tracker.release()
            return None
        if not new_project_id:
            new_project_id = await _resolve_credential_project(
                new_file, new_data, tag="ANTIGRAVITY STREAM"
            )
            if not new_project_id:
                log.warning(
                    f"[ANTIGRAVITY STREAM] 换号目标缺少 project_id 且补齐失败: {new_file}"
                )
                if lease_tracker is not None:
                    await lease_tracker.release()
                return None
        new_target_url, new_headers, new_payload, new_request_id = await _build_generation_target(
            inner_request=inner_request,
            model_name=model_name,
            project_id=new_project_id,
            access_token=new_access_token,
            credential_data=new_data,
            credential_key=new_file,
            stream=True,
            image_request=image_request,
        )
        current_file, credential_data = new_file, new_data
        access_token, project_id = new_access_token, new_project_id
        proxy_url = get_effective_proxy_url(new_data)
        target_url, auth_headers = new_target_url, new_headers
        if headers:
            auth_headers.update(headers)
        final_payload, request_id = new_payload, new_request_id
        return True

    # 最近一次 apply_cred_result 拒绝候选的原因，写入换号摘要供面板展示。
    apply_failure: Dict[str, str] = {"reason": ""}
    # 最近一次换号扫描的跳过原因（养号预算等），候选为 None 时写进摘要。
    alternate_skip: Dict[str, str] = {}

    async def apply_cred_result(
        cred_result: Tuple[str, Dict[str, Any]], *, rebuild_payload: bool = True
    ) -> bool:
        nonlocal current_file, credential_data, access_token, project_id, auth_headers, final_payload, proxy_url, request_id, target_url
        new_file, new_data = cred_result
        apply_failure["reason"] = ""
        if new_file in rate_limited_credentials and not image_request:
            log.warning(
                f"[ANTIGRAVITY STREAM] 备选账号已被本请求标记限流，跳过: {new_file}"
            )
            apply_failure["reason"] = "rate_limited"
            return False
        new_access_token = new_data.get("access_token") or new_data.get("token")
        if not new_access_token:
            log.warning(
                f"[ANTIGRAVITY STREAM] 备选账号没有 access_token，无法发送: {new_file}"
            )
            apply_failure["reason"] = "no_token"
            return False
        new_project_id = str(new_data.get("project_id") or "").strip()
        if not new_project_id:
            # project_id 缺失不等于账号不可用：先按 loadCodeAssist → onboardUser
            # 补齐（与面板「检验」同一条链路），补上就继续发，补不上才算不可发送。
            new_project_id = await _resolve_credential_project(
                new_file, new_data, tag="ANTIGRAVITY STREAM"
            )
            if not new_project_id:
                log.warning(
                    f"[ANTIGRAVITY STREAM] 备选账号缺少 project_id 且补齐失败，"
                    f"未发送: {new_file}"
                )
                apply_failure["reason"] = "no_project"
                return False
        rebuilt = bool(rebuild_payload)
        if not rebuilt:
            # 换号/换轨道时旧 URL 与请求体不能复用；仅地区换出口的同一账号
            # 才允许走轻量重建。
            rebuilt = (
                is_antigravity_business_credential(new_data)
                != is_antigravity_business_credential(credential_data)
                or new_project_id != project_id
            )
        if rebuilt:
            new_target_url, new_headers, new_payload, new_request_id = await _build_generation_target(
                inner_request=inner_request,
                model_name=model_name,
                project_id=new_project_id,
                access_token=new_access_token,
                credential_data=new_data,
                credential_key=new_file,
                stream=True,
                image_request=image_request,
            )
            target_url, auth_headers = new_target_url, new_headers
            if headers:
                auth_headers.update(headers)
            final_payload, request_id = new_payload, new_request_id
        current_file, credential_data = new_file, new_data
        if lease_tracker is not None:
            lease_tracker.activate_reserved(
                new_file, new_data.pop("_image_lease_id", None)
            )
        access_token, project_id = new_access_token, new_project_id
        proxy_url = get_effective_proxy_url(new_data)
        if not rebuilt:
            auth_headers["Authorization"] = f"Bearer {new_access_token}"
            final_payload["project"] = new_project_id
        return True

    first_output_budget = (None if image_request else _text_first_output_budget(model_name, chain, seconds))
    retry_trace = None
    used_alternate = False
    alternate_reselects = 0  # 候选在本地准入被拒后已补选次数
    sent_attempts = 0
    attempt = 0
    capacity_retry_used = False  # 容量型 503 的一次原号重试已用掉（每请求一次）
    while attempt <= max_retries:
        track_retry = retry_trace is not None and (used_alternate or capacity_retry_used)
        success_recorded = False  # 标记是否已记录成功
        need_retry = False  # 标记是否需要重试
        alternate_ready = False
        same_account_retry = False  # 地区拒绝换 IP 后，用同一账号重试
        capacity_same_account_retry = False  # 本次同号重试是否由容量 503 触发
        usage_attempt = None
        usage_metadata = upstream_model = None
        usage_remainder = ""

        # 普通文本按轮转取得账号，只执行全池准入和养号检查。
        # 本地等待单独计时，不计入上游耗时（时效性统计口径 B 只算真实上游时间）。
        from src.antigravity_pacing import (
            CredentialSlotWaitTimeout,
            acquire_paced_credential_slot,
            release_credential_slot,
        )

        if image_request:
            from src.antigravity_pacing import (
                release_limited_credential_slot as release_credential_slot,
            )

        slot_holder = current_file  # 槽位归属固定为本轮尝试的账号，重试换号不影响释放
        pacing_waited = 0.0

        deadline = first_output_budget.deadline() if first_output_budget else None
        stream = stream_post_async(
            url=target_url,
            body=final_payload,
            native=native,
            headers=auth_headers,
            proxy_url=proxy_url,
            transport="antigravity",
            **({"idle_timeout": GEMINI4_REQUEST_TIMEOUT_SECONDS} if not image_request and model_name.startswith("gemini-4-") else {}),
            **({"first_output_deadline": deadline} if deadline else {}),
        )
        # 遥测采集点放在实际发送处：@observe_stream 装饰的是 stream_post_async，
        # 但流式链路上 begin() 没有被调用（2026-12-01 实测：流式 200 而遥测零事件，
        # 非流式正常）。这里直接持有 attempt，不依赖装饰器层的参数转发。
        telemetry_attempt = None
        telemetry_status = None
        try:
            from src.antigravity_telemetry import telemetry_service

            telemetry_attempt = await telemetry_service.begin(
                target_url, final_payload, auth_headers, proxy_url, "antigravity")
        except Exception as exc:  # noqa: BLE001 - 采集失败不得影响生成
            log.debug(f"[TELEMETRY] begin 异常: {type(exc).__name__}: {exc}")
        slot_acquired = False
        admission = None
        try:
            admission = await acquire_paced_credential_slot(
                slot_holder, limited=image_request, require_dynamic=not image_request,
            )
            pacing_waited += admission.waited
            slot_acquired = True
            if not image_request and (
                current_file in rate_limited_credentials
                or not await _text_credential_is_available(current_file, model_name)
            ):
                log.info(f"[ANTIGRAVITY] 跳过预选后已冷却或429失败的凭证: {current_file} / {model_name}")
                rate_limited_credentials.add(current_file)
                if retry_config["retry_enabled"] and attempt < max_retries and await refresh_credential_fast():
                    attempt += 1
                    continue
                response = _upstream_403_to_503(last_error_response) if last_error_response is not None else _account_pool_429()
                _fast_error_fallback(model_name, chain, response, "local_admission")
                await record_billing_once(False, response=response)
                yield response
                return
            usage_attempt = await begin_account_usage(slot_holder)
            attempted_credentials.add(current_file)
            attempt_started = time.monotonic()  # 本次上游尝试起点（时效性统计口径 B）
            if pacing_waited >= 0.2:
                log.debug(
                    f"[PACING] 本次上游尝试前置等待 {pacing_waited:.2f}s（未计入上游耗时）"
                )

            if track_retry:
                last_error_response = None
            sent_attempts += 1
            admission.started()
            if track_retry:
                retry_trace.sending(
                    current_file, final_payload.get("model") or model_name,
                    same_account=capacity_retry_used,
                )
            output = stream
            if deadline is not None:
                output = gate_first_output(stream, deadline.timer, next_model)
            # Gemini 4 uses the normal request deadline, including an active stream.
            request_limit = first_output_budget.remaining() if not image_request and model_name.startswith("gemini-4-") else None
            async with asyncio.timeout(request_limit):
                async for chunk in output:
                    if is_detached():
                        late_response = chunk if isinstance(chunk, Response) else Response(status_code=200)
                        telemetry_status = late_response.status_code
                        await _record_late_outcome(current_file, model_name, late_response, time.monotonic() - attempt_started)
                        return
                    if telemetry_attempt is not None:
                        try:
                            telemetry_attempt.observe(chunk)
                        except Exception:  # noqa: BLE001
                            pass
                    # 判断是否是Response对象
                    if isinstance(chunk, Response):
                        telemetry_status = chunk.status_code
                        if success_recorded and not image_request:
                            max_retries = attempt
                        status_code = chunk.status_code
                        last_error_response = chunk  # 记录最后一次错误

                        # 缓存错误解析结果,避免重复decode
                        error_body = None
                        try:
                            error_body = chunk.body.decode('utf-8') if isinstance(chunk.body, bytes) else str(chunk.body)
                        except Exception:
                            error_body = ""
                        _annotate_upstream_error(
                            chunk, error_body, request_id=request_id, credential_name=current_file,
                            model=model_name, upstream_request=final_payload, image_request=image_request,
                        )
                        response_elapsed = time.monotonic() - attempt_started
                        if track_retry:
                            retry_trace.respond(status_code, response_elapsed, chunk)
                        # 侧车合成 502：上游未应答，按传输层失败处理（短冷却、不记错误码）。
                        relay_failure = is_relay_transport_failure(
                            getattr(chunk, "headers", None), error_body
                        )
                        if relay_failure:
                            tag = await _note_relay_failure(
                                current_file, getattr(chunk, "headers", None), error_body or ""
                            )
                            log.warning(
                                f"[ANTIGRAVITY STREAM] 侧车传输层失败（非上游 5xx）, "
                                f"凭证: {current_file}, tag: {tag or '无'}, "
                                f"正文: {(error_body or '')[:120]!r}"
                            )
                        # 失败归因与账号处置统一走 failure policy：侧车 502 只压 60s，
                        # 容量型 503 只降权，配额型 503 只冷模型，服务级 503 与
                        # 500/502 冷藏配置时长。链路层不再自行判断要不要冷藏账号。
                        disposition = await decide_failure(
                            status_code, error_body or "", relay_failure=relay_failure
                        )
                        await apply_hold(credential_manager, current_file, disposition)

                        # 403 必须先分类；429/503/配置错误码继续走通用重试。
                        allow_alternate = text_retry_decision(
                            retry_config, status_code, image=image_request
                        )
                        if (
                            allow_alternate is not None
                            or status_code == 403
                            or _is_retryable_status(status_code, DISABLE_ERROR_CODES)
                        ):
                            log.warning(
                                f"[ANTIGRAVITY STREAM] 流式请求失败 (status={status_code}), "
                                f"凭证: {current_file}, "
                                f"分类: {disposition.describe() if status_code >= 500 or status_code == 429 or relay_failure else '-'}, "
                                f"traceId: {_upstream_trace_id(getattr(chunk, 'headers', None)) or '无'}"
                            )

                            # 解析冷却时间（明确重置时间优先，其余 429 只短冷却）
                            cooldown_until = None
                            if status_code == 429 or disposition.model_cooldown:
                                cooldown_until = await _resolve_error_cooldown(
                                    status_code, error_body, current_file,
                                    headers=getattr(chunk, "headers", None),
                                )

                            if disposition.demote_round_robin:
                                # 容量 503 归咎不到账号，但同一个号在窗口里会被反复撞上：
                                # 把它在轮转队列里往后挪几步（软降权），不写冷却、不禁用。
                                await _demote_capacity_account(current_file)

                            classified_403 = None
                            if status_code == 403:
                                classified_403 = await _handle_antigravity_403(
                                    credential_name=current_file,
                                    credential_data=credential_data,
                                    model_name=model_name,
                                    error_text=error_body or "",
                                )
                                cooldown_until = classified_403.cooldown_until
                                # 停用与冷藏统一由动作表执行；403 处理器只判定分类
                                # 与「是否停用」，不再直接写账号字段。
                                forbidden = decide(
                                    status_code, error_body or "",
                                    forbidden_category=classified_403.decision.category,
                                )
                                await apply_action(
                                    credential_manager, current_file, forbidden,
                                    disable_account=classified_403.disable_account,
                                )
                                # 所有会把账号移出轮转的 403 都隔离释放出口：
                                # 没拿到 200 之前不再持有 IP。地区/绑定类 403 例外，
                                # 它们的分支是换出口重试，释放只会制造漂移。
                                _cat = classified_403.decision.category
                                if should_release_after_403(_cat):
                                    try:
                                        await quarantine_account(
                                            current_file,
                                            category=_cat,
                                            disable=should_disable_after_403(
                                                _cat, classified_403.disable_account
                                            ),
                                        )
                                    except Exception as exc:  # noqa: BLE001
                                        log.warning(
                                            f"[QUARANTINE] 403 release failed for {current_file}: "
                                            f"{type(exc).__name__}: {exc}"
                                        )

                            if status_code == 429:
                                # 归因带上该账号的恢复时刻，监控可直接显示「何时能再用」。
                                chunk.rate_limit = with_reset_at(
                                    getattr(chunk, "rate_limit", None), cooldown_until
                                )

                            # 记录错误并切换凭证
                            # 网关耗时只在最终结果时记一次：重试耗尽/重试关闭/403 判定不再重试
                            capacity_error = disposition.retry_same_account
                            retry_capacity_here = _should_retry_same_account(
                                # 换号已经用过就不再补试：同一容量窗口里换过的号也在 503，
                                # 再打一次注定失败，只多一次上游往返和延迟。
                                requested=(
                                    capacity_error
                                    and not used_alternate
                                    and not success_recorded
                                ),
                                already_retried=capacity_retry_used,
                                retry_enabled=retry_config["retry_enabled"],
                                attempt=attempt,
                                max_retries=max_retries,
                            )
                            stream_final_failure = (
                                (attempt >= max_retries and not retry_capacity_here)
                                or not retry_config["retry_enabled"]
                                or (status_code in (403, 429) and not allow_alternate)
                            )
                            await record_api_call_error(
                                credential_manager, current_file, status_code,
                                cooldown_until, mode="antigravity", model_name=model_name,
                                error_message=error_body,
                                upstream_seconds=time.monotonic() - attempt_started,
                                gateway_seconds=(time.monotonic() - gateway_started) if stream_final_failure else None,
                                record_error_state=disposition.record_error_state,
                            )

                            if capacity_error and not success_recorded and _fast_fallback_target(model_name, chain):
                                record_capacity_window(model_name, disposition.upstream_delay_seconds)
                                if disposition.upstream_model:
                                    record_capacity_window(disposition.upstream_model, disposition.upstream_delay_seconds)
                                _fast_error_fallback(
                                    model_name, chain,
                                    _apply_upstream_retry_after(last_error_response, disposition.upstream_delay_seconds),
                                    REASON_CAPACITY_503,
                                )
                            if relay_failure and not success_recorded:
                                _fast_error_fallback(model_name, chain, last_error_response, "transport_error")

                            if allow_alternate is not None:
                                if status_code not in (403, 503):
                                    await handle_error_with_retry(
                                        credential_manager, status_code, current_file,
                                        False, attempt, max_retries,
                                        mode="antigravity", error_text=error_body or "",
                                        relay_failure=relay_failure,
                                    )
                                if (
                                    not success_recorded
                                    and allow_alternate
                                    and sent_attempts == 1
                                    and attempt < max_retries
                                ):
                                    if not capacity_error:
                                        max_retries = attempt
                                    retry_trace = TextRetryTrace(
                                        current_file, final_payload.get("model") or model_name,
                                        chunk, response_elapsed,
                                    )
                                    alternate_skip.clear()
                                    try:
                                        candidate = await alternate_account(
                                            credential_manager, "antigravity", model_name, current_file,
                                            credential_data, retry_interval,
                                            reason_out=alternate_skip,
                                        )
                                    except Exception:
                                        if not capacity_error:
                                            raise
                                        candidate = None
                                    else:
                                        retry_trace.selected(
                                            candidate[0] if candidate else None,
                                            model_name,
                                            reason="" if candidate else alternate_skip.get("reason", ""),
                                        )
                                    if candidate and await apply_cred_result(candidate):
                                        used_alternate = True
                                        max_retries = attempt + 1
                                        alternate_ready = True
                                        break
                                    if candidate and retry_trace is not None:
                                        retry_trace.not_sent_reason(
                                            apply_failure.get("reason") or "not_sendable"
                                        )

                            # 只有「模型级容量」这一类允许原号再试一次：
                            # 不写 model_cooldowns（cooldown_until 保持 None）、不 sleep，
                            # 再失败就透传上游 503。
                            if retry_capacity_here:
                                capacity_retry_used = True
                                if retry_trace is not None:
                                    max_retries = attempt + 1
                                log.warning(
                                    "[ANTIGRAVITY STREAM] 503 分类=模型级容量耗尽，"
                                    "立即原号重试一次: "
                                    f"{current_file} / {model_name}, "
                                    f"{disposition.describe()}"
                                )
                                need_retry = True
                                same_account_retry = True
                                capacity_same_account_retry = True
                                break

                            if capacity_error:
                                # 容量型 503 的一次原号重试已经用掉：不再换号重投。
                                # 先记窗口（后续请求入口直接跳过本模型），有降级链
                                # 就改投下一个模型，没有才把上游 503 交给客户端。
                                record_capacity_window(
                                    model_name, disposition.upstream_delay_seconds
                                )
                                if disposition.upstream_model:
                                    record_capacity_window(
                                        disposition.upstream_model,
                                        disposition.upstream_delay_seconds,
                                    )
                                chunk = _apply_upstream_retry_after(
                                    chunk, disposition.upstream_delay_seconds
                                )
                                fallback_model = _next_fallback_model(chain, model_name)
                                if fallback_model is not None:
                                    log.warning(
                                        "[ANTIGRAVITY STREAM] 模型级容量 503，降级到 "
                                        f"{fallback_model}（原 {model_name}）: {current_file}"
                                    )
                                    raise CapacityFallbackRequired(
                                        model_name, fallback_model, chunk
                                    )
                                log.error(
                                    "[ANTIGRAVITY STREAM] 模型级容量 503 不再重试，"
                                    f"透传上游错误: {current_file} / {model_name}"
                                )
                                await record_billing_once(False, response=chunk)
                                await _alert_all_accounts_unavailable_if_needed(
                                    model_name, attempted_credentials
                                )
                                yield chunk
                                return

                            if allow_alternate is not None:
                                if not success_recorded and status_code in (429, 502, 503):
                                    _fast_error_fallback(model_name, chain, chunk, "retry_exhausted")
                                await record_billing_once(False, response=chunk)
                                await _alert_all_accounts_unavailable_if_needed(model_name, attempted_credentials)
                                yield _upstream_403_to_503(chunk)
                                return

                            if (
                                classified_403 is not None
                                and not used_alternate
                                and not success_recorded
                                and classified_403.rebind_retry
                                and region_rebinds.get(current_file, 0) < _REGION_REBIND_LIMIT
                            ):
                                fresh = await _retry_same_account_on_new_egress(
                                    current_file, credential_data
                                )
                                if fresh and await apply_cred_result(
                                    (current_file, fresh), rebuild_payload=False
                                ):
                                    region_rebinds[current_file] = (
                                        region_rebinds.get(current_file, 0) + 1
                                    )
                                    attempted_credentials.discard(current_file)
                                    rate_limited_credentials.discard(current_file)
                                    need_retry = True
                                    same_account_retry = True
                                    break

                            if status_code in (403, 429):
                                if status_code == 429 and await check_should_auto_ban(status_code):
                                    await handle_auto_ban(credential_manager, status_code, current_file, mode="antigravity")
                                await record_billing_once(False, response=chunk)
                                await _alert_all_accounts_unavailable_if_needed(model_name, attempted_credentials)
                                yield chunk
                                return

                            should_retry = await handle_error_with_retry(
                                credential_manager, status_code, current_file,
                                retry_config["retry_enabled"], attempt, max_retries,
                                mode="antigravity",
                                error_text=error_body or "",
                            )

                            if should_retry and attempt < max_retries and lease_tracker is not None:
                                await lease_tracker.release()

                            if (
                                should_retry
                                and next_cred_task is None
                                and attempt < max_retries
                                and not image_request
                            ):
                                next_cred_task = asyncio.create_task(
                                    credential_manager.get_valid_credential(
                                        mode="antigravity", model_name=model_name,
                                        exclude_filenames=set(rate_limited_credentials),
                                    )
                                )

                            if should_retry and attempt < max_retries:
                                need_retry = True
                                break  # 跳出内层循环，准备重试
                            else:
                                # 不重试，直接返回原始错误（上游 403 改写为 503）
                                log.error(f"[ANTIGRAVITY STREAM] 达到最大重试次数或不应重试，返回原始错误")
                                await record_billing_once(False, response=chunk)
                                await _alert_all_accounts_unavailable_if_needed(
                                    model_name, attempted_credentials
                                )
                                yield _upstream_403_to_503(chunk)
                                return
                        else:
                            # 错误码不在禁用码当中，直接返回，无需重试
                            log.error(f"[ANTIGRAVITY STREAM] 流式请求失败，非重试错误码 (status={status_code}), 凭证: {current_file}, traceId: {_upstream_trace_id(getattr(chunk, 'headers', None)) or '无'}")
                            await record_api_call_error(
                                credential_manager, current_file, status_code,
                                None, mode="antigravity", model_name=model_name,
                                error_message=error_body,
                                upstream_seconds=time.monotonic() - attempt_started,
                                gateway_seconds=time.monotonic() - gateway_started
                            )
                            await record_billing_once(False, status_code=status_code)
                            await _alert_all_accounts_unavailable_if_needed(
                                model_name, attempted_credentials
                            )
                            yield chunk
                            return
                    else:
                        # 不是Response，说明是真流，直接yield返回
                        if track_retry and not success_recorded:
                            retry_trace.respond(200, time.monotonic() - attempt_started)
                        done = consume_usage_chunk(chunk)
                        next_model = None
                        # 只在第一个chunk时记录成功
                        if not success_recorded:
                            from src.antigravity_pacing import note_success

                            note_success(current_file)
                            await record_api_call_success(
                                credential_manager, current_file, mode="antigravity", model_name=model_name,
                                upstream_seconds=time.monotonic() - attempt_started,
                                gateway_seconds=time.monotonic() - gateway_started
                            )
                            success_recorded = True
                            log.debug(f"[ANTIGRAVITY STREAM] 开始接收流式响应，模型: {model_name}")

                        if done and not image_request:
                            await record_billing_once(True, status_code=200)
                        yield chunk

            if is_detached():
                # An empty late stream must not start a new account attempt.
                await _record_late_transport_failure(current_file, model_name, ValueError("empty upstream response"))
                return

            if alternate_ready:
                attempt += 1
                continue

            # 流式请求完成，检查结果
            if track_retry and not need_retry:
                retry_trace.respond(200, time.monotonic() - attempt_started)
            if success_recorded:
                if native and usage_remainder:
                    consume_usage_chunk("\n")
                if usage_attempt:
                    await usage_attempt.confirm(usage_metadata)
                mark_stage("usage_confirmed")
                log.debug(f"[ANTIGRAVITY STREAM] 流式响应完成，模型: {model_name}")
                mark_stage("billing_enter")
                await record_billing_once(True, status_code=200)
                return
            elif not need_retry:
                # 没有收到任何数据（空回复），需要重试
                log.warning(f"[ANTIGRAVITY STREAM] 收到空回复，无任何内容，凭证: {current_file}")
                await record_api_call_error(
                    credential_manager, current_file, 200,
                    None, mode="antigravity", model_name=model_name,
                    error_message="Empty response from API",
                    upstream_seconds=time.monotonic() - attempt_started,
                    gateway_seconds=(time.monotonic() - gateway_started)
                        if (attempt >= max_retries or not retry_config["retry_enabled"]) else None
                )
                if attempt < max_retries:
                    need_retry = True
                else:
                    log.error(f"[ANTIGRAVITY STREAM] 空回复达到最大重试次数")
                    await record_billing_once(False)
                    yield Response(
                        content=json.dumps({"error": "服务返回空回复"}),
                        status_code=500,
                        media_type="application/json"
                    )
                    return
            
            # 统一处理重试
            if need_retry:
                if same_account_retry:
                    same_account_retry = False
                    if capacity_same_account_retry:
                        # 决策处已打印过原因，这里不再重复。
                        capacity_same_account_retry = False
                    else:
                        log.warning(
                            "[ANTIGRAVITY STREAM] 代理绑定故障已修复，用同一账号重试: "
                            f"{current_file} / {model_name}"
                        )
                    attempt += 1
                    continue

                log.info(f"[ANTIGRAVITY STREAM] 重试请求 (attempt {attempt + 2}/{max_retries + 1})...")

                if lease_tracker is not None:
                    await lease_tracker.release()

                switched, next_cred_task = await _switch_credential_for_retry(
                    next_cred_task=next_cred_task,
                    retry_interval=(
                        min(retry_interval * (2 ** attempt), 30.0) * random.uniform(0.5, 1.5)
                        if not image_request and last_error_response is not None and last_error_response.status_code == 429
                        else retry_interval
                    ),
                    refresh_credential_fast=refresh_credential_fast,
                    apply_cred_result=apply_cred_result,
                    log_prefix="[ANTIGRAVITY STREAM]",
                    stop_when_unavailable=not image_request and last_error_response is not None and last_error_response.status_code == 429,
                )
                if not switched:
                    log.error("[ANTIGRAVITY STREAM] 重试时无可用凭证或令牌")
                    return_upstream_error = last_error_response is not None and (
                        last_error_response.status_code == 503
                        or (not image_request and last_error_response.status_code == 429)
                    )
                    await record_billing_once(False, response=last_error_response if return_upstream_error else None)
                    await _alert_all_accounts_unavailable_if_needed(
                        model_name, attempted_credentials
                    )
                    if return_upstream_error:
                        yield last_error_response
                        return
                    yield Response(
                        content=json.dumps({"error": "当前无可用凭证"}),
                        status_code=500,
                        media_type="application/json"
                    )
                    return
                attempt += 1
                continue  # 重试

        except FirstOutputTimeoutError as exc:
            if next_model:
                exc.model = model_name
                raise
            await record_billing_once(False, status_code=504)
            yield _first_output_timeout_response()
            return
        except (CredentialSlotWaitTimeout, AccountUsageLimitReached) as exc:
            if admission is not None:
                admission.close()
            if slot_acquired:
                slot_acquired = False
                release_credential_slot(slot_holder)
                await release_dynamic_warmup_slot(slot_holder)
            await record_local_capture(slot_holder, model_name, reason=exc.rate_limit.reason)
            rate_limited_credentials.add(slot_holder)
            local_reason = str(getattr(exc.rate_limit, "reason", "") or "")
            if (
                used_alternate
                and local_reason in ("warmup_capacity", "account_usage_limit")
                and alternate_reselects < _MAX_ALTERNATE_RESELECTS
                and retry_config["retry_enabled"]
            ):
                # 换号选中的候选在本地准入被拒（养号小时预算/槽位）：
                # 换下一个候选，而不是把上游 503 原样透传给客户端。
                alternate_reselects += 1
                alternate_skip.clear()
                try:
                    candidate = await alternate_account(
                        credential_manager, "antigravity", model_name, slot_holder,
                        credential_data, retry_interval,
                        reason_out=alternate_skip,
                    )
                except Exception:
                    candidate = None
                if candidate:
                    if retry_trace is not None:
                        retry_trace.selected(candidate[0], model_name, reason=local_reason)
                    if await apply_cred_result(candidate):
                        max_retries = attempt + 1
                        attempt += 1
                        continue
                    if retry_trace is not None:
                        retry_trace.not_sent_reason(
                            apply_failure.get("reason") or "not_sendable"
                        )
                elif retry_trace is not None:
                    # 已经选过一次候选（只是没发出去），这里只补原因，
                    # 不能把状态退回 no_candidate。
                    retry_trace.not_sent_reason(
                        alternate_skip.get("reason") or local_reason
                    )
            if not used_alternate and exc.rate_limit.reason == "account_usage_limit":
                # A locally rejected candidate consumed no upstream attempt.
                if await refresh_credential_fast():
                    continue
            elif retry_config["retry_enabled"] and attempt < max_retries:
                log.info(
                    f"[PACING] 账号 {slot_holder} 本地槽位繁忙，尝试切换其他账号"
                )
                if await refresh_credential_fast():
                    attempt += 1
                    continue
            response = (
                last_error_response if used_alternate and last_error_response is not None
                else _credential_slot_backpressure_response(exc)
            )
            _fast_error_fallback(model_name, chain, response, "local_admission")
            await record_billing_once(False, response=response)
            yield response
            return
        except CapacityFallbackRequired:
            # 模型级容量 503 且配置了降级链：交给外层换模型重投。
            raise
        except Exception as e:
            if is_detached():
                await _record_late_transport_failure(current_file, model_name, e)
                return

            if not image_request and model_name.startswith("gemini-4-") and isinstance(e, (httpx.TimeoutException, TimeoutError)):
                await record_billing_once(False, status_code=504)
                yield _first_output_timeout_response()
                return
            if isinstance(e, (httpx.TransportError, ConnectionError, TimeoutError)) and not success_recorded and not image_request:
                response = Response('{"error":"上游连接失败"}', status_code=502, media_type="application/json")
                _fast_error_fallback(model_name, chain, response, "transport_error")

            if last_error_response is not None and last_error_response.status_code in (403, 429):
                await record_billing_once(False, response=last_error_response)
                yield last_error_response
                return
            if success_recorded and not image_request:
                max_retries = attempt
            log.error(f"[ANTIGRAVITY STREAM] 流式请求异常: {e}, 凭证: {current_file}")
            if attempt < max_retries:
                log.info(f"[ANTIGRAVITY STREAM] 异常后重试 (attempt {attempt + 2}/{max_retries + 1})...")
                await asyncio.sleep(retry_interval)
                attempt += 1
                continue
            else:
                # 所有重试都失败，返回最后一次的错误（如果有）
                log.error(f"[ANTIGRAVITY STREAM] 所有重试均失败，最后异常: {e}")
                if last_error_response:
                    await record_billing_once(False, response=last_error_response)
                    await _alert_all_accounts_unavailable_if_needed(
                        model_name, attempted_credentials
                    )
                    yield _upstream_403_to_503(last_error_response)
                else:
                    # 如果没有记录到错误响应，返回500错误
                    await record_billing_once(False, status_code=500)
                    yield Response(
                        content=json.dumps({"error": f"流式请求异常: {str(e)}"}),
                        status_code=500,
                        media_type="application/json"
                    )
                return
        finally:
            if admission is not None:
                admission.close()

            try:
                if usage_attempt:
                    if native and usage_remainder:
                        consume_usage_chunk("\n")
                    await finish_cleanup(usage_attempt.confirm(usage_metadata))
            finally:
                try:
                    # Release synchronous ownership in the task that acquired it.
                    if slot_acquired:
                        release_credential_slot(slot_holder)
                        await release_dynamic_warmup_slot(slot_holder)
                finally:
                    if telemetry_attempt is not None:
                        try:
                            if telemetry_status is None:
                                telemetry_status = 200
                            telemetry_attempt.finish(telemetry_status)
                        except Exception:  # noqa: BLE001
                            pass
                    await aclose_quietly(stream, "[ANTIGRAVITY STREAM]")

    # 所有重试均已耗尽（while 循环正常结束），返回最后记录的错误
    log.error("[ANTIGRAVITY STREAM] 所有重试均失败")
    if last_error_response:
        await record_billing_once(False, response=last_error_response)
        await _alert_all_accounts_unavailable_if_needed(
            model_name, attempted_credentials
        )
        yield _upstream_403_to_503(last_error_response)
    else:
        await record_billing_once(False, status_code=502)
        yield Response(
            content=json.dumps({"error": "请求失败，所有重试均已耗尽"}),
            status_code=502,
            media_type="application/json"
        )


class _ImageCredentialLeaseTracker:
    """Keep one request's image-account lease release idempotent and cancellation-safe."""

    def __init__(self) -> None:
        self._credential_name: Optional[str] = None
        self._lease_id: Optional[str] = None

    async def activate(
        self, credential_name: str, lease_id: Optional[str]
    ) -> None:
        await self.release()
        self.activate_reserved(credential_name, lease_id)

    def activate_reserved(
        self, credential_name: str, lease_id: Optional[str]
    ) -> None:
        if lease_id:
            if self._lease_id is not None:
                raise RuntimeError("image credential lease was replaced before release")
            self._credential_name = credential_name
            self._lease_id = lease_id

    async def release(self) -> None:
        credential_name = self._credential_name
        lease_id = self._lease_id
        self._credential_name = None
        self._lease_id = None
        if credential_name and lease_id:
            await finish_cleanup(credential_manager.release_image_credential(
                credential_name, lease_id
            ))


async def _model_attempts(body, native, headers, api_key_id, lease_tracker, request_model, settings):
    original = request_model or body.get("model", "")
    started = time.monotonic()
    retired_models: Set[str] = set()
    fallback_trace = ModelFallbackTrace()
    while True:
        def make_inner():
            return _stream_request_inner(
                body=body, native=native, headers=headers, api_key_id=api_key_id,
                lease_tracker=lease_tracker, request_model=original, fallback_settings=settings,
                gateway_started=started, model_fallback_trace=fallback_trace,
            )
        observe = settings[1] > 0 and _fast_fallback_target(body.get("model", ""), settings[0])
        inner = observed_stream(make_inner) if observe else make_inner()
        try:
            async for item in inner:
                yield item
            return
        except FirstOutputTimeoutError as exc:
            fallback_trace.record(REASON_TTFT_TIMEOUT, getattr(exc, "model", body.get("model", "")), exc.next_model)
            body = {**body, "model": exc.next_model}
        except CapacityFallbackRequired as exc:
            # 模型级容量 503：窗口内换号无意义，改投链上下一个模型；降级目标也
            # 被拒时把上游 503（含 Retry-After）交回客户端。
            fallback_trace.record(exc.reason, exc.model, exc.next_model)
            retired_models.add(exc.model)
            if exc.next_model in retired_models:
                yield exc.response
                return
            retired_models.add(exc.next_model)
            body = {**body, "model": exc.next_model}
        finally:
            await aclose_quietly(inner, "[ANTIGRAVITY TTFT]")


async def _fallback_settings() -> tuple[list[str], int]:
    return (
        await get_antigravity_model_fallback_chain(),
        await get_antigravity_ttft_fallback_seconds(),
    )


@bind_claude_stream
async def stream_request(
    body: Dict[str, Any],
    native: bool = False,
    headers: Optional[Dict[str, str]] = None,
    api_key_id: str = "env",
    request_model: Optional[str] = None,
    fallback_settings: tuple[list[str], int] | None = None,
):
    """转发单次逻辑请求，只在提交首个有效输出前允许延迟降级。

    Args:
        body: 模型及 Gemini 请求体。
        native: 是否保留上游原始字节块。
        headers: 附加请求头。
        api_key_id: 用于权限与计费的调用方标识。
        request_model: 客户端最初请求的模型名。
        fallback_settings: 非流式入口已读取的降级链及秒数，避免中途重新读配置。

    Yields:
        上游响应块或协议错误响应。
    """
    lease_tracker = _ImageCredentialLeaseTracker()
    if fallback_settings is None:
        image = is_antigravity_image_request(body.get("model", ""), body.get("request", body))
        fallback_settings = ([], 0) if image else await _fallback_settings()
    inner = _model_attempts(
        body, native, headers, api_key_id, lease_tracker, request_model, fallback_settings,
    )
    try:
        workflow = getattr(body.get('request', body), 'workflow_contract', None)
        if workflow is not None:
            from src.workflow_contracts import validate_workflow_response
            response = validate_workflow_response(await collect_streaming_response(inner), workflow)
            if response.status_code != 200:
                yield response
                return
            yield b'data: ' + response.body + b'\n\n'
            return
        async for item in inner:
            yield item
    except UnknownAntigravityModelError as exc:
        yield _model_enum_error_response(exc)
    finally:
        # 显式关闭内层生成器：消费者提前断开时立即归还并发槽位/上游流/图片 lease，
        # 不依赖 async generator 被 GC 终结的时机（否则槽位可能被短暂计为在飞）。
        await aclose_quietly(inner, "[ANTIGRAVITY STREAM]")
        # Releasing the consumer closes image leases on disconnect/cancellation.
        await lease_tracker.release()


async def _non_stream_image_request_inner(
    body: Dict[str, Any],
    headers: Optional[Dict[str, str]],
    api_key_id: str,
    lease_tracker: _ImageCredentialLeaseTracker,
    request_model: Optional[str] = None,
) -> Response:
    """Image-specific account scheduling and dynamic model resolution."""
    requested_model = body.get("model", "")
    inner_request = body.get("request", body)
    retry_config = await get_retry_config()
    retry_enabled = bool(retry_config.get("retry_enabled", True))
    configured_attempts = int(retry_config.get("max_retries", 2)) + 1
    # 图片链路只换一次账号：首个账号 429/502/503 后换到下一个账号再试一次即收尾。
    # 出图单次可达 10s，再往上堆尝试会同时放大上游压力和客户端等待，收益很小。
    max_account_attempts = min(max(configured_attempts, 1), 2) if retry_enabled else 1
    disable_error_codes = await get_auto_ban_error_codes()
    attempted_credentials: Set[str] = set()
    region_rebinds: Dict[str, int] = {}  # 同一请求内该账号已为地区拒绝换过的出口 IP 数
    last_response: Optional[Response] = None
    last_was_capacity = False
    last_was_slot_backpressure = False
    final_payload = None
    last_request_id = f"image-{uuid.uuid4()}"
    billing_recorded = False
    from src.request_timing import mark_stage
    mark_stage("api_started")
    gateway_started = time.monotonic()  # 网关处理起点（时效性统计口径 A）

    async def record_billing_once(
        success: bool,
        credential_name: str,
        response_payload: Any = None,
        status_code: Optional[int] = None,
        *, response=None,
    ) -> None:
        nonlocal billing_recorded
        if billing_recorded:
            return
        billing_recorded = True
        try:
            recorder = await get_billing_recorder()
            await recorder.record(
                **_billing_response_fields(response, status_code, last_request_id, credential_name,
                                           requested_model, final_payload),
                usage_metadata=extract_usage_metadata(response_payload),
                success=success,
                api_key_id=api_key_id,
                task_type="image",
                gateway_seconds=time.monotonic() - gateway_started,
                upstream_model=extract_model_version(response_payload),
                request_model=request_model or requested_model,
            )
        except Exception as exc:
            log.warning(
                f"[BILLING] failed to record image request: {type(exc).__name__}"
            )

    account_attempt = 0
    while account_attempt < max_account_attempts:
        await lease_tracker.release()
        cred_result = await credential_manager.get_valid_credential(
            mode="antigravity",
            model_name=requested_model,
            exclude_filenames=attempted_credentials,
            image_request=True,
        )
        if not cred_result:
            if last_response is None:
                last_response = _selection_usage_rejection()
                last_was_slot_backpressure = last_response is not None
            break

        current_file, credential_data = cred_result
        await lease_tracker.activate(
            current_file, credential_data.pop("_image_lease_id", None)
        )
        if current_file in attempted_credentials:
            await lease_tracker.release()
            break
        attempted_credentials.add(current_file)
        account_attempt += 1
        access_token = credential_data.get("access_token") or credential_data.get(
            "token"
        )
        project_id = str(credential_data.get("project_id") or "").strip()
        if access_token and not project_id:
            # 图片账号同样依赖 project_id：先补齐，补不上再换号。
            project_id = await _resolve_credential_project(
                current_file, credential_data, tag="ANTIGRAVITY IMAGE"
            )
        if not access_token or not project_id:
            await lease_tracker.release()
            await record_api_call_error(
                credential_manager,
                current_file,
                500,
                None,
                mode="antigravity",
                model_name=requested_model,
                error_message="Image credential missing access token or project_id",
            )
            continue

        resolved_model = await resolve_dynamic_image_model_for_credential(
            credential_name=current_file,
            credential_data=credential_data,
            requested_model=requested_model,
        )
        image_target_url, auth_headers, final_payload, last_request_id = await _build_generation_target(
            inner_request=inner_request,
            model_name=resolved_model,
            project_id=project_id,
            access_token=access_token,
            credential_data=credential_data,
            credential_key=current_file,
            stream=False,
            image_request=True,
        )
        bind_capture_credential(current_file, final_payload, credential_data)
        if headers:
            auth_headers.update(headers)

        # 图片请求同时受单账号在飞上限约束。
        from src.antigravity_pacing import (
            CredentialSlotWaitTimeout,
            acquire_paced_credential_slot,
            release_limited_credential_slot,
        )

        pacing_waited = 0.0

        started = time.monotonic()  # 兜底：槽位获取异常时 except 分支仍有耗时基准
        slot_acquired = False
        admission = None
        try:
            admission = await acquire_paced_credential_slot(current_file, limited=True)
            pacing_waited += admission.waited
            slot_acquired = True
            started = time.monotonic()

            call_result = await _post_image_generate(
                headers=auth_headers,
                json_body=final_payload,
                url=image_target_url,
                proxy_url=get_effective_proxy_url(credential_data),
                timeout=300.0,
                request_id=last_request_id,
                credential_name=current_file,
                start_admission=admission,
            )
        except (CredentialSlotWaitTimeout, AccountUsageLimitReached) as exc:
            await record_local_capture(current_file, requested_model, reason=exc.rate_limit.reason)
            last_response = _credential_slot_backpressure_response(exc)
            last_response.billing_attempt = {
                "request_id": last_request_id, "credential_name": current_file,
                "model": requested_model, "upstream_request": final_payload,
            }
            last_was_slot_backpressure = True
            if exc.rate_limit.reason == "account_usage_limit":
                account_attempt -= 1
            await lease_tracker.release()
            continue
        except Exception as exc:
            elapsed = time.monotonic() - started
            await _record_image_account_outcome(
                current_file, success=False, latency_seconds=elapsed
            )
            await lease_tracker.release()
            log.warning(
                "[ANTIGRAVITY IMAGE] account transport failed: "
                f"credential={current_file}, tier={credential_data.get('tier')}, "
                f"elapsed={elapsed:.3f}s, error={type(exc).__name__}"
            )
            continue
        finally:
            if admission is not None:
                admission.close()
            # 只有实际获取成功才归还，背压异常不能误释放其他请求的槽位
            if slot_acquired:
                release_limited_credential_slot(current_file)
                await release_dynamic_warmup_slot(current_file)

        response = call_result.response
        last_was_slot_backpressure = False
        elapsed = time.monotonic() - started
        status_code = response.status_code
        response_payload = _safe_response_json(response) if response.content else None
        error_text = ""
        if status_code != 200:
            try:
                error_text = response.text
            except Exception:
                error_text = ""
        log.info(
            "[ANTIGRAVITY IMAGE] upstream result: "
            f"request_id={last_request_id}, credential={current_file}, "
            f"tier={credential_data.get('tier')}, "
            f"model={resolved_model}, host={call_result.host}, status={status_code}, "
            f"upstream_calls={len(call_result.attempts)}, elapsed={elapsed:.3f}s, "
            f"queue={pacing_waited:.3f}s"
        )

        if status_code == 200:
            from src.antigravity_pacing import note_success

            note_success(current_file)
            await _record_image_account_outcome(
                current_file, success=True, latency_seconds=elapsed
            )
            await lease_tracker.release()
            await record_api_call_success(
                credential_manager,
                current_file,
                mode="antigravity",
                model_name=requested_model,
                upstream_seconds=elapsed,
                gateway_seconds=time.monotonic() - gateway_started,
            )
            await record_billing_once(True, current_file, response_payload, status_code=200)
            return Response(
                content=response.content,
                status_code=200,
                headers=get_decoded_response_headers(response.headers),
            )

        last_response = Response(
            content=response.content,
            status_code=status_code,
            headers=get_decoded_response_headers(response.headers),
        )
        _annotate_upstream_error(
            last_response, error_text, request_id=last_request_id, credential_name=current_file,
            model=requested_model, upstream_request=final_payload, image_request=True,
        )
        # 图像链路同样走 failure policy：侧车合成 502 只压一跳短窗（此前图像路径
        # 没有 relay 豁免，一次代理抖动就会把图像账号冷藏半天）；容量型 503 只
        # 降权，服务级 503 与 500/502 才冷藏。
        image_relay_failure = is_relay_transport_failure(
            getattr(response, "headers", None), error_text or ""
        )
        if image_relay_failure:
            strip_relay_failure_header(getattr(last_response, "headers", None))
            log.warning(
                f"[ANTIGRAVITY IMAGE] 侧车传输层失败（非上游 5xx）, 凭证: {current_file}, "
                f"tag: {relay_failure_tag(getattr(response, 'headers', None)) or '无'}, "
                f"正文: {(error_text or '')[:120]!r}"
            )
        disposition = await decide_failure(
            status_code, error_text or "", relay_failure=image_relay_failure
        )
        await apply_hold(credential_manager, current_file, disposition)
        last_was_capacity = disposition.retry_same_account
        if last_was_capacity and status_code != 429:
            await _record_image_account_outcome(
                current_file,
                success=False,
                capacity_failure=True,
                latency_seconds=elapsed,
            )
            await lease_tracker.release()
            continue

        await _record_image_account_outcome(
            current_file, success=False, latency_seconds=elapsed
        )
        await lease_tracker.release()
        cooldown_until = None
        classified_403 = None
        if status_code == 429 or disposition.model_cooldown:
            cooldown_until = await _resolve_error_cooldown(
                status_code, error_text, current_file,
                headers=getattr(response, "headers", None),
            )
        if status_code == 403:
            classified_403 = await _handle_antigravity_403(
                credential_name=current_file,
                credential_data=credential_data,
                model_name=requested_model,
                error_text=error_text,
            )
            cooldown_until = classified_403.cooldown_until
            # 与文本链路共用同一个执行入口（动作表决定停用）。
            forbidden = decide(
                status_code, error_text or "",
                forbidden_category=classified_403.decision.category,
            )
            await apply_action(
                credential_manager, current_file, forbidden,
                disable_account=classified_403.disable_account,
            )
        if status_code == 429:
            # 归因带上恢复时刻，并给客户端一个 Retry-After：429 的语义是「这个账号
            # 这个模型要等到 reset」，不是一个可以立刻重试的瞬时错误。
            last_response.rate_limit = with_reset_at(
                getattr(last_response, "rate_limit", None), cooldown_until
            )
            retry_after = retry_after_seconds(cooldown_until)
            if retry_after:
                last_response.headers["retry-after"] = retry_after
        if (
            classified_403 is not None
            and classified_403.rebind_retry
            and region_rebinds.get(current_file, 0) < _REGION_REBIND_LIMIT
        ):
            fresh = await _retry_same_account_on_new_egress(
                current_file, credential_data
            )
            if fresh:
                region_rebinds[current_file] = (
                    region_rebinds.get(current_file, 0) + 1
                )
                attempted_credentials.discard(current_file)
                log.warning(
                    "[ANTIGRAVITY IMAGE] 代理绑定故障已修复，重新进入候选: "
                    f"{current_file} / {requested_model}"
                )
                account_attempt += 1
                continue

        # 429/502/503 都是「这个账号这次不行，换一个可能行」：free 与 pro 的图片
        # 额度互不相干（同一分钟 free 号 429、pro 号 200 已实测），502/503 多为
        # 单账号链路或容量问题。因此这三类不能像 400/403 一样直接终止，换一次账号
        # 再试；attempted_credentials 保证不重复同一账号，max_account_attempts
        # 已固定为 2（只切换一次）。
        retryable = status_code not in (400, 403) and (
            status_code in (404, 429, 500, 502, 503) or status_code in disable_error_codes
        )
        will_retry = retry_enabled and retryable and account_attempt < max_account_attempts
        await record_api_call_error(
            credential_manager,
            current_file,
            status_code,
            cooldown_until,
            mode="antigravity",
            model_name=requested_model,
            error_message=error_text,
            upstream_seconds=elapsed,
            gateway_seconds=None if will_retry else time.monotonic() - gateway_started,
        )

        if will_retry and status_code in (429, 502, 503):
            reason = getattr(getattr(last_response, "rate_limit", None), "reason", None)
            log.warning(
                f"[ANTIGRAVITY IMAGE] {status_code} 换号重试: "
                f"credential={current_file}"
                + (f", reason={reason}" if reason else "")
                + f", attempt={account_attempt}/{max_account_attempts}, model={requested_model}"
            )

        if not will_retry:
            break

    billing_credential = next(iter(attempted_credentials), "unknown")
    await record_billing_once(
        False,
        billing_credential,
        response=last_response,
    )
    if last_response is not None:
        if last_was_slot_backpressure:
            return last_response
        if not last_was_capacity:
            await _alert_all_accounts_unavailable_if_needed(
                requested_model, attempted_credentials
            )
        return last_response

    await _alert_all_accounts_unavailable_if_needed(
        requested_model, attempted_credentials or None
    )
    return Response(
        content=json.dumps({"error": "当前无可用图片凭证"}),
        status_code=500,
        media_type="application/json",
    )


async def _non_stream_image_request(
    body: Dict[str, Any],
    headers: Optional[Dict[str, str]],
    api_key_id: str,
    request_model: Optional[str] = None,
) -> Response:
    lease_tracker = _ImageCredentialLeaseTracker()
    try:
        return await _non_stream_image_request_inner(
            body, headers, api_key_id, lease_tracker, request_model=request_model
        )
    finally:
        # Covers success, errors, timeouts, task cancellation and client disconnects.
        await lease_tracker.release()


def _convert_unknown_model_errors(func):
    from functools import wraps

    @wraps(func)
    async def wrapper(*args, **kwargs):
        try:
            return await func(*args, **kwargs)
        except UnknownAntigravityModelError as exc:
            return _model_enum_error_response(exc)

    return wrapper


@_convert_unknown_model_errors
@bind_claude_request
async def non_stream_request(
    body: Dict[str, Any],
    headers: Optional[Dict[str, str]] = None,
    api_key_id: str = "env",
    request_model: Optional[str] = None,
) -> Response:
    """
    非流式请求函数

    Args:
        body: 请求体
        headers: 额外的请求头

    Returns:
        Response对象
    """
    model_name = body.get("model", "")
    original_model = request_model or model_name  # Preserve the pre-normalization client model.
    inner_request = body.get("request", body)
    if is_antigravity_image_request(model_name, inner_request):
        return await _non_stream_image_request(body, headers, api_key_id, request_model=original_model)

    settings = await _fallback_settings()
    gateway_started = time.monotonic()
    retired_models: Set[str] = set()
    fallback_trace = ModelFallbackTrace()
    while True:
        try:
            make_attempt = lambda: _non_stream_text_attempt(
                body, headers, api_key_id, original_model, settings, gateway_started,
                fallback_trace,
            )
            if settings[1] > 0 and _fast_fallback_target(body.get("model", ""), settings[0]):
                return await observed_request(make_attempt)
            return await make_attempt()
        except FirstOutputTimeoutError as exc:
            fallback_trace.record(REASON_TTFT_TIMEOUT, getattr(exc, "model", body.get("model", "")), exc.next_model)
            body = {**body, "model": exc.next_model}
        except CapacityFallbackRequired as exc:
            fallback_trace.record(exc.reason, exc.model, exc.next_model)
            # 模型级容量 503：本模型在这个窗口里换号也不会成功，改投链上下一个
            # 模型；链尾或降级目标也被判容量时，把上游 503（含 Retry-After）交回。
            retired_models.add(exc.model)
            if exc.next_model in retired_models:
                return exc.response
            retired_models.add(exc.next_model)
            body = {**body, "model": exc.next_model}


async def _non_stream_text_attempt(body, headers, api_key_id, original_model, settings, gateway_started,
                                   model_fallback_trace=None):
    model_name = body["model"] if "model" in body else ""
    # 否则使用传统非流式模式
    log.debug("[ANTIGRAVITY] 使用传统非流式模式")
    from src.request_timing import (
        database_timing_scope,
        defer_after_send,
        mark_stage,
        measure_phase,
    )
    mark_stage("api_started")
    # 1. 获取有效凭证
    # 该模型还在容量窗口里就不要再去撞：有降级链就入口改投下一跳。
    model_name = _skip_capacity_window(model_name, settings[0], model_fallback_trace)
    selected_model, cred_result = await _select_text_credential(model_name, settings[0], model_fallback_trace)
    model_name = selected_model
    next_model = _next_fallback_model(settings[0], model_name) if settings[1] else None

    if not cred_result:
        # 文本号池暂时不可用返回429，不作为内部故障。
        log.error("[ANTIGRAVITY] 当前无可用凭证")
        await _alert_all_accounts_unavailable_if_needed(model_name)
        from src.call_monitor import record_gateway_rejection
        response = _account_pool_429()
        await record_gateway_rejection(
            response.rate_limit, api_key_id=api_key_id, model=model_name,
            request_model=original_model,
            model_fallback=model_fallback_trace.snapshot() if model_fallback_trace is not None else None,
            gateway_seconds=time.monotonic() - gateway_started,
        )
        return response

    current_file, credential_data = cred_result
    access_token = credential_data.get("access_token") or credential_data.get("token")
    proxy_url = get_effective_proxy_url(credential_data)
    project_id = str(credential_data.get("project_id") or "").strip()

    if not access_token:
        log.error(f"[ANTIGRAVITY] No access token in credential: {current_file}")
        await _alert_all_accounts_unavailable_if_needed(
            model_name, {current_file}
        )
        return Response(
            content=json.dumps({"error": "凭证中没有访问令牌"}),
            status_code=500,
            media_type="application/json"
        )

    if not project_id:
        project_id = await _resolve_credential_project(
            current_file, credential_data, tag="ANTIGRAVITY"
        )
        if not project_id:
            log.error(
                f"[ANTIGRAVITY] 凭证缺少 project_id 且自动补齐失败: {current_file}"
            )
            await _alert_all_accounts_unavailable_if_needed(model_name, {current_file})
            return Response(
                content=json.dumps({"error": "凭证缺少 project_id，且自动补齐失败"}),
                status_code=500,
                media_type="application/json",
            )

    # 2. 构建URL、请求头与请求体（按账号轨道选择 consumer / business）
    inner_request = body.get("request", body)
    target_url, auth_headers, final_payload, request_id = await _build_generation_target(
        inner_request=inner_request,
        model_name=model_name,
        project_id=project_id,
        access_token=access_token,
        credential_data=credential_data,
        credential_key=current_file,
        stream=False,
    )
    if headers:
        auth_headers.update(headers)

    # 3. 调用post_async进行请求
    retry_config = await get_retry_config()
    max_retries = retry_config["max_retries"]
    retry_interval = retry_config["retry_interval"]

    DISABLE_ERROR_CODES = await get_auto_ban_error_codes()  # 禁用凭证的错误码
    last_error_response = None  # 记录最后一次的错误响应
    next_cred_task = None  # 预热的下一个凭证任务
    attempted_credentials: set[str] = set()
    rate_limited_credentials: set[str] = set()  # 当前模型上429失败或发送前已冷却的凭证
    region_rebinds: Dict[str, int] = {}  # 同一请求内每个账号已为地区拒绝换过的出口 IP 数
    usage_metadata = None
    upstream_model = None  # 上游响应 modelVersion：真实执行模型
    billing_recorded = False
    billing_gateway_seconds: Optional[float] = None  # 响应成型时的网关耗时（计费后置仍用它）

    async def record_billing_once(
        success: bool,
        response_payload: Any = None,
        status_code: Optional[int] = None,
        *, response=None,
    ):
        if is_detached():
            return
        nonlocal billing_recorded, usage_metadata, upstream_model, billing_gateway_seconds
        if billing_recorded:
            return
        billing_recorded = True
        if response_payload is not None:
            usage_metadata = extract_usage_metadata(response_payload) or usage_metadata
            upstream_model = extract_model_version(response_payload) or upstream_model
        # 后置执行时（响应已发出）仍按「响应成型那一刻」的网关耗时入账，
        # 不能把发送与写库的时间算进 gateway_seconds。
        gateway_elapsed = (
            billing_gateway_seconds
            if billing_gateway_seconds is not None
            else time.monotonic() - gateway_started
        )
        try:
            recorder = await get_billing_recorder()
            fallback_summary = (
                model_fallback_trace.snapshot() if model_fallback_trace is not None else None
            )
            await recorder.record(
                **_billing_response_fields(response, status_code, request_id, current_file, model_name, final_payload),
                **({"text_account_retry": retry_trace.snapshot()} if retry_trace else {}),
                **({"model_fallback": fallback_summary} if fallback_summary else {}),
                usage_metadata=usage_metadata,
                success=success,
                api_key_id=api_key_id,
                gateway_seconds=gateway_elapsed,
                upstream_model=upstream_model,
                request_model=original_model,
            )
        except Exception as exc:
            log.warning(f"[BILLING] failed to record non-stream request: {type(exc).__name__}")

    async def refresh_credential_fast():
        nonlocal current_file, credential_data, access_token, auth_headers, project_id, final_payload, proxy_url, request_id, target_url
        with measure_phase("credential_lookup"), database_timing_scope("credential"):
            cred_result = await credential_manager.get_valid_credential(
                mode="antigravity", model_name=model_name,
                exclude_filenames=set(rate_limited_credentials),
            )
        if not cred_result:
            return None
        new_file, new_data = cred_result
        if new_file in rate_limited_credentials:
            return None
        new_access_token = new_data.get("access_token") or new_data.get("token")
        new_project_id = str(new_data.get("project_id") or "").strip()
        if not new_access_token:
            return None
        if not new_project_id:
            new_project_id = await _resolve_credential_project(
                new_file, new_data, tag="ANTIGRAVITY"
            )
            if not new_project_id:
                log.warning(
                    f"[ANTIGRAVITY] 换号目标缺少 project_id 且补齐失败: {new_file}"
                )
                return None
        new_target_url, new_headers, new_payload, new_request_id = await _build_generation_target(
            inner_request=inner_request,
            model_name=model_name,
            project_id=new_project_id,
            access_token=new_access_token,
            credential_data=new_data,
            credential_key=new_file,
            stream=False,
        )
        current_file, credential_data = new_file, new_data
        access_token, project_id = new_access_token, new_project_id
        proxy_url = get_effective_proxy_url(new_data)
        target_url, auth_headers = new_target_url, new_headers
        if headers:
            auth_headers.update(headers)
        final_payload, request_id = new_payload, new_request_id
        return True

    # 最近一次 apply_cred_result 拒绝候选的原因，写入换号摘要供面板展示。
    apply_failure: Dict[str, str] = {"reason": ""}
    # 最近一次换号扫描的跳过原因（养号预算等），候选为 None 时写进摘要。
    alternate_skip: Dict[str, str] = {}

    async def apply_cred_result(
        cred_result: Tuple[str, Dict[str, Any]], *, rebuild_payload: bool = True
    ) -> bool:
        nonlocal current_file, credential_data, access_token, project_id, auth_headers, final_payload, proxy_url, request_id, target_url
        new_file, new_data = cred_result
        apply_failure["reason"] = ""
        if new_file in rate_limited_credentials:
            log.warning(
                f"[ANTIGRAVITY] 备选账号已被本请求标记限流，跳过: {new_file}"
            )
            apply_failure["reason"] = "rate_limited"
            return False
        new_access_token = new_data.get("access_token") or new_data.get("token")
        if not new_access_token:
            log.warning(
                f"[ANTIGRAVITY] 备选账号没有 access_token，无法发送: {new_file}"
            )
            apply_failure["reason"] = "no_token"
            return False
        new_project_id = str(new_data.get("project_id") or "").strip()
        if not new_project_id:
            # 与流式路径一致：project_id 缺失先补齐，补不上才判为不可发送。
            new_project_id = await _resolve_credential_project(
                new_file, new_data, tag="ANTIGRAVITY"
            )
            if not new_project_id:
                log.warning(
                    f"[ANTIGRAVITY] 备选账号缺少 project_id 且补齐失败，未发送: {new_file}"
                )
                apply_failure["reason"] = "no_project"
                return False
        rebuilt = bool(rebuild_payload)
        if not rebuilt:
            rebuilt = (
                is_antigravity_business_credential(new_data)
                != is_antigravity_business_credential(credential_data)
                or new_project_id != project_id
            )
        if rebuilt:
            new_target_url, new_headers, new_payload, new_request_id = await _build_generation_target(
                inner_request=inner_request,
                model_name=model_name,
                project_id=new_project_id,
                access_token=new_access_token,
                credential_data=new_data,
                credential_key=new_file,
                stream=False,
            )
            target_url, auth_headers = new_target_url, new_headers
            if headers:
                auth_headers.update(headers)
            final_payload, request_id = new_payload, new_request_id
        current_file, credential_data = new_file, new_data
        access_token, project_id = new_access_token, new_project_id
        proxy_url = get_effective_proxy_url(new_data)
        if not rebuilt:
            auth_headers["Authorization"] = f"Bearer {new_access_token}"
            final_payload["project"] = new_project_id
        return True

    first_output_budget = _text_first_output_budget(model_name, settings[0], settings[1])
    retry_trace = None
    used_alternate = False
    alternate_reselects = 0  # 候选在本地准入被拒后已补选次数
    sent_attempts = 0
    attempt = 0
    capacity_retry_used = False  # 容量型 503 的一次原号重试已用掉
    while attempt <= max_retries:
        track_retry = retry_trace is not None and (used_alternate or capacity_retry_used)
        need_retry = False  # 标记是否需要重试

        # 普通文本按轮转取得账号，只执行全池准入和养号检查
        from src.antigravity_pacing import (
            CredentialSlotWaitTimeout,
            acquire_paced_credential_slot,
            release_credential_slot,
        )

        slot_holder = current_file  # 槽位归属固定为本轮尝试的账号，重试换号不影响释放
        pacing_waited = 0.0

        slot_acquired = False
        admission = None
        try:
            with measure_phase("slot_acquire"):
                admission = await acquire_paced_credential_slot(slot_holder, require_dynamic=True)
            pacing_waited += admission.waited
            slot_acquired = True
            if (
                current_file in rate_limited_credentials
                or not await _text_credential_is_available(current_file, model_name)
            ):
                log.info(f"[ANTIGRAVITY] 跳过预选后已冷却或429失败的凭证: {current_file} / {model_name}")
                rate_limited_credentials.add(current_file)
                if retry_config["retry_enabled"] and attempt < max_retries and await refresh_credential_fast():
                    attempt += 1
                    continue
                response = _upstream_403_to_503(last_error_response) if last_error_response is not None else _account_pool_429()
                _fast_error_fallback(model_name, settings[0], response, "local_admission")
                await record_billing_once(False, response=response)
                return response
            with measure_phase("usage_admission"):
                usage_attempt = await begin_account_usage(slot_holder)
            attempted_credentials.add(current_file)
            attempt_started = time.monotonic()  # 本次上游尝试起点（时效性统计口径 B）
            if pacing_waited >= 0.2:
                log.debug(
                    f"[PACING] 本次上游尝试前置等待 {pacing_waited:.2f}s（未计入上游耗时）"
                )

            mark_stage("post_enter")
            if track_retry:
                last_error_response = None
            sent_attempts += 1
            admission.started()
            if track_retry:
                retry_trace.sending(
                    current_file, final_payload.get("model") or model_name,
                    same_account=capacity_retry_used,
                )
            deadline = first_output_budget.deadline() if first_output_budget else None
            post = post_async(
                url=target_url,
                json=final_payload,
                headers=auth_headers,
                proxy_url=proxy_url,
                transport="antigravity",
                timeout=GEMINI4_REQUEST_TIMEOUT_SECONDS if model_name.startswith("gemini-4-") else 300.0,
                **({"first_output_deadline": deadline} if deadline else {}),
            )
            if deadline:
                try:
                    async with deadline.timer:
                        if model_name.startswith("gemini-4-"):
                            async with asyncio.timeout(first_output_budget.remaining()):
                                response = await post
                        else:
                            response = await post
                except TimeoutError as exc:
                    if deadline.timer.expired():
                        raise FirstOutputTimeoutError(next_model) from exc
                    raise
            else:
                response = await post
            mark_stage("post_exit")
            upstream_elapsed = time.monotonic() - attempt_started
            if is_detached():
                if usage_attempt and response.status_code not in (403, 429):
                    await usage_attempt.confirm_response(response)
                await _record_late_outcome(current_file, model_name, response, upstream_elapsed)
                return Response(status_code=204)
            if track_retry:
                retry_trace.respond(response.status_code, upstream_elapsed)
            if usage_attempt and response.status_code not in (403, 429):
                await usage_attempt.confirm_response(response)
            mark_stage("usage_confirmed")

            status_code = response.status_code

            # 成功
            if status_code == 200:
                # 检查是否为空回复
                if not response.content or len(response.content) == 0:
                    log.warning(f"[ANTIGRAVITY] 收到200响应但内容为空，凭证: {current_file}")
                    
                    # 记录错误
                    await record_api_call_error(
                        credential_manager, current_file, 200,
                        None, mode="antigravity", model_name=model_name,
                        error_message="Empty response from API",
                        upstream_seconds=upstream_elapsed,
                        gateway_seconds=(time.monotonic() - gateway_started)
                            if (attempt >= max_retries or not retry_config["retry_enabled"]) else None
                    )
                    
                    if attempt < max_retries:
                        need_retry = True
                    else:
                        log.error(f"[ANTIGRAVITY] 空回复达到最大重试次数")
                        await record_billing_once(False)
                        return Response(
                            content=json.dumps({"error": "服务返回空回复"}),
                            status_code=500,
                            media_type="application/json"
                        )
                else:
                    # 正常响应
                    from src.antigravity_pacing import note_success

                    note_success(current_file)
                    await record_api_call_success(
                        credential_manager, current_file, mode="antigravity", model_name=model_name,
                        upstream_seconds=upstream_elapsed,
                        gateway_seconds=time.monotonic() - gateway_started
                    )
                    mark_stage("credential_saved")
                    mark_stage("billing_enter")
                    # 计费写库（PG）实测 p50 5.8ms / p90 12.4ms / p99 33ms，
                    # 原来挡在响应之前：上游末包 1.864s，客户端 1.900s 才收到。
                    # 改成「响应体发出之后再写」：客户端不再为这笔写库等待，
                    # gateway_seconds 用冻结值保持原有口径。没有计时上下文时
                    # （直接调用本函数）退回同步写入。
                    billing_gateway_seconds = time.monotonic() - gateway_started
                    billing_payload = (
                        _safe_response_json(response) if response.content else None
                    )

                    async def _record_billing_after_send() -> None:
                        await record_billing_once(True, billing_payload, status_code=200)

                    deferred = defer_after_send(_record_billing_after_send)
                    if deferred:
                        mark_stage("billing_deferred")
                    else:
                        await record_billing_once(True, billing_payload, status_code=200)
                    downstream = Response(
                        content=response.content,
                        status_code=200,
                        headers=get_decoded_response_headers(response.headers)
                    )
                    workflow = getattr(inner_request, 'workflow_contract', None)
                    if workflow is not None:
                        from src.workflow_contracts import validate_workflow_response
                        return validate_workflow_response(downstream, workflow)
                    return downstream

            # 失败 - 记录最后一次错误
            if status_code != 200:
                last_error_response = Response(
                    content=response.content,
                    status_code=status_code,
                    headers=get_decoded_response_headers(response.headers)
                )

                # 判断是否需要重试
                # 缓存错误文本,避免重复解析
                error_text = ""
                try:
                    error_text = response.text
                except Exception:
                    pass
                _annotate_upstream_error(
                    last_error_response, error_text, request_id=request_id,
                    credential_name=current_file, model=model_name, upstream_request=final_payload,
                )
                # 侧车合成 502 = 上游一个字节都没回（传输层失败），不是上游 5xx。
                # 标记出来：只压 60s 短窗、不写面板错误码、不占用账号级冷藏时长。
                relay_failure = is_relay_transport_failure(
                    getattr(response, "headers", None), error_text
                )
                if relay_failure:
                    strip_relay_failure_header(getattr(last_error_response, "headers", None))
                    tag = await _note_relay_failure(
                        current_file, getattr(response, "headers", None), error_text
                    )
                    log.warning(
                        f"[ANTIGRAVITY] 侧车传输层失败（非上游 5xx）, 凭证: {current_file}, "
                        f"tag: {tag or '无'}, 正文: {error_text[:120]!r}"
                    )
                if track_retry:
                    retry_trace.respond(status_code, upstream_elapsed, last_error_response)
                # 失败归因与账号处置与流式路径共用同一个 policy：不再各自判断。
                disposition = await decide_failure(
                    status_code, error_text or "", relay_failure=relay_failure
                )
                await apply_hold(credential_manager, current_file, disposition)

                allow_alternate = text_retry_decision(
                    retry_config, status_code, image=False
                )
                if (
                    allow_alternate is not None
                    or status_code == 403
                    or _is_retryable_status(status_code, DISABLE_ERROR_CODES)
                ):
                    log.warning(
                        f"[ANTIGRAVITY] 非流式请求失败 (status={status_code}), "
                        f"凭证: {current_file}, "
                        f"分类: {disposition.describe() if status_code >= 500 or status_code == 429 or relay_failure else '-'}, "
                        f"traceId: {_upstream_trace_id(getattr(response, 'headers', None)) or '无'}"
                    )

                    # 解析冷却时间（明确重置时间优先，其余 429 只短冷却）
                    cooldown_until = None
                    if status_code == 429 or disposition.model_cooldown:
                        cooldown_until = await _resolve_error_cooldown(
                            status_code, error_text, current_file,
                            headers=getattr(response, "headers", None),
                        )

                    if disposition.demote_round_robin:
                        # 容量 503 归咎不到账号，但同一个号在窗口里会被反复撞上：
                        # 把它在轮转队列里往后挪几步（软降权），不写冷却、不禁用。
                        await _demote_capacity_account(current_file)

                    classified_403 = None
                    if status_code == 403:
                        classified_403 = await _handle_antigravity_403(
                            credential_name=current_file,
                            credential_data=credential_data,
                            model_name=model_name,
                            error_text=error_text,
                        )
                        cooldown_until = classified_403.cooldown_until
                        # 与流式路径共用同一个执行入口（动作表决定停用）。
                        forbidden = decide(
                            status_code, error_text or "",
                            forbidden_category=classified_403.decision.category,
                        )
                        await apply_action(
                            credential_manager, current_file, forbidden,
                            disable_account=classified_403.disable_account,
                        )

                    if status_code == 429:
                        last_error_response.rate_limit = with_reset_at(
                            getattr(last_error_response, "rate_limit", None),
                            cooldown_until,
                        )

                    # 记录错误并切换凭证
                    # 网关耗时只在最终结果时记一次：重试耗尽/重试关闭/403 判定不再重试
                    capacity_error = disposition.retry_same_account
                    retry_capacity_here = _should_retry_same_account(
                        # 换号已经用过就不再补试：同一容量窗口里换过的号也在 503。
                        requested=capacity_error and not used_alternate,
                        already_retried=capacity_retry_used,
                        retry_enabled=retry_config["retry_enabled"],
                        attempt=attempt,
                        max_retries=max_retries,
                    )
                    ns_final_failure = (
                        (attempt >= max_retries and not retry_capacity_here)
                        or not retry_config["retry_enabled"]
                        or (status_code in (403, 429) and not allow_alternate)
                    )
                    await record_api_call_error(
                        credential_manager, current_file, status_code,
                        cooldown_until, mode="antigravity", model_name=model_name,
                        error_message=error_text,
                        upstream_seconds=upstream_elapsed,
                        gateway_seconds=(time.monotonic() - gateway_started) if ns_final_failure else None,
                        record_error_state=disposition.record_error_state,
                    )

                    if capacity_error and _fast_fallback_target(model_name, settings[0]):
                        record_capacity_window(model_name, disposition.upstream_delay_seconds)
                        if disposition.upstream_model:
                            record_capacity_window(disposition.upstream_model, disposition.upstream_delay_seconds)
                        _fast_error_fallback(
                            model_name, settings[0],
                            _apply_upstream_retry_after(last_error_response, disposition.upstream_delay_seconds),
                            REASON_CAPACITY_503,
                        )
                    if relay_failure:
                        _fast_error_fallback(model_name, settings[0], last_error_response, "transport_error")

                    if allow_alternate is not None:
                        if status_code not in (403, 503):
                            await handle_error_with_retry(
                                credential_manager, status_code, current_file,
                                False, attempt, max_retries,
                                mode="antigravity", error_text=error_text or "",
                                relay_failure=relay_failure,
                            )
                        if (
                            allow_alternate
                            and sent_attempts == 1
                            and attempt < max_retries
                        ):
                            if not capacity_error:
                                max_retries = attempt
                            retry_trace = TextRetryTrace(
                                current_file, final_payload.get("model") or model_name,
                                last_error_response, upstream_elapsed,
                            )
                            alternate_skip.clear()
                            try:
                                candidate = await alternate_account(
                                    credential_manager, "antigravity", model_name, current_file,
                                    credential_data, retry_interval,
                                    reason_out=alternate_skip,
                                )
                            except Exception:
                                if not capacity_error:
                                    raise
                                candidate = None
                            else:
                                retry_trace.selected(
                                    candidate[0] if candidate else None,
                                    model_name,
                                    reason="" if candidate else alternate_skip.get("reason", ""),
                                )
                            if candidate and await apply_cred_result(candidate):
                                used_alternate = True
                                max_retries = attempt + 1
                                attempt += 1
                                continue
                            if candidate and retry_trace is not None:
                                retry_trace.not_sent_reason(
                                    apply_failure.get("reason") or "not_sendable"
                                )

                    # 只有「模型级容量」这一类允许原号再试一次：
                    # 不写 model_cooldowns（cooldown_until 保持 None）、不 sleep，
                    # 再失败就透传上游 503。
                    if retry_capacity_here:
                        capacity_retry_used = True
                        if retry_trace is not None:
                            max_retries = attempt + 1
                        log.warning(
                            "[ANTIGRAVITY] 503 分类=模型级容量耗尽，"
                            "立即原号重试一次: "
                            f"{current_file} / {model_name}, "
                            f"{disposition.describe()}"
                        )
                        attempt += 1
                        continue

                    if capacity_error:
                        # 容量型 503 的一次原号重试已经用掉：不再换号重投。
                        # 先记窗口（后续请求入口直接跳过本模型），有降级链
                        # 就改投下一个模型，没有才把上游 503 交给客户端。
                        record_capacity_window(
                            model_name, disposition.upstream_delay_seconds
                        )
                        if disposition.upstream_model:
                            record_capacity_window(
                                disposition.upstream_model,
                                disposition.upstream_delay_seconds,
                            )
                        last_error_response = _apply_upstream_retry_after(
                            last_error_response, disposition.upstream_delay_seconds
                        )
                        fallback_model = _next_fallback_model(settings[0], model_name)
                        if fallback_model is not None:
                            log.warning(
                                "[ANTIGRAVITY] 模型级容量 503，降级到 "
                                f"{fallback_model}（原 {model_name}）: {current_file}"
                            )
                            raise CapacityFallbackRequired(
                                model_name, fallback_model, last_error_response
                            )
                        log.error(
                            "[ANTIGRAVITY] 模型级容量 503 不再重试，"
                            f"透传上游错误: {current_file} / {model_name}"
                        )
                        await record_billing_once(False, response=last_error_response)
                        await _alert_all_accounts_unavailable_if_needed(
                            model_name, attempted_credentials
                        )
                        return last_error_response

                    if allow_alternate is not None:
                        if status_code in (429, 502, 503):
                            _fast_error_fallback(model_name, settings[0], last_error_response, "retry_exhausted")
                        await record_billing_once(False, response=last_error_response)
                        await _alert_all_accounts_unavailable_if_needed(model_name, attempted_credentials)
                        return _upstream_403_to_503(last_error_response)

                    if (
                        classified_403 is not None
                        and not used_alternate
                        and classified_403.rebind_retry
                        and region_rebinds.get(current_file, 0) < _REGION_REBIND_LIMIT
                    ):
                        fresh = await _retry_same_account_on_new_egress(
                            current_file, credential_data
                        )
                        if fresh and await apply_cred_result(
                            (current_file, fresh), rebuild_payload=False
                        ):
                            region_rebinds[current_file] = (
                                region_rebinds.get(current_file, 0) + 1
                            )
                            attempted_credentials.discard(current_file)
                            rate_limited_credentials.discard(current_file)
                            log.warning(
                                "[ANTIGRAVITY] 代理绑定故障已修复，用同一账号重试: "
                                f"{current_file} / {model_name}"
                            )
                            attempt += 1
                            continue

                    if status_code in (403, 429):
                        if status_code == 429 and await check_should_auto_ban(status_code):
                            await handle_auto_ban(credential_manager, status_code, current_file, mode="antigravity")
                        await record_billing_once(False, response=last_error_response)
                        await _alert_all_accounts_unavailable_if_needed(model_name, attempted_credentials)
                        return last_error_response

                    should_retry = await handle_error_with_retry(
                        credential_manager, status_code, current_file,
                        retry_config["retry_enabled"], attempt, max_retries,
                        mode="antigravity",
                        error_text=error_text or "",
                    )

                    if should_retry and next_cred_task is None and attempt < max_retries:
                        next_cred_task = asyncio.create_task(
                            credential_manager.get_valid_credential(
                                mode="antigravity", model_name=model_name,
                                exclude_filenames=set(rate_limited_credentials),
                            )
                        )

                    if should_retry and attempt < max_retries:
                        need_retry = True
                    else:
                        # 不重试，直接返回原始错误（上游 403 改写为 503）
                        log.error(f"[ANTIGRAVITY] 达到最大重试次数或不应重试，返回原始错误")
                        await record_billing_once(False, response=last_error_response)
                        await _alert_all_accounts_unavailable_if_needed(
                            model_name, attempted_credentials
                        )
                        return _upstream_403_to_503(last_error_response)
                else:
                    # 错误码不在禁用码当中，直接返回，无需重试
                    log.error(f"[ANTIGRAVITY] 非流式请求失败，非重试错误码 (status={status_code}), 凭证: {current_file}, traceId: {_upstream_trace_id(getattr(response, 'headers', None)) or '无'}")
                    await record_api_call_error(
                        credential_manager, current_file, status_code,
                        None, mode="antigravity", model_name=model_name,
                        error_message=error_text,
                        upstream_seconds=upstream_elapsed,
                        gateway_seconds=time.monotonic() - gateway_started
                    )
                    await record_billing_once(False, _safe_response_json(response) if response.content else None, status_code=status_code)
                    await _alert_all_accounts_unavailable_if_needed(
                        model_name, attempted_credentials
                    )
                    return last_error_response
            
            # 统一处理重试
            if need_retry:
                log.info(f"[ANTIGRAVITY] 重试请求 (attempt {attempt + 2}/{max_retries + 1})...")

                switched, next_cred_task = await _switch_credential_for_retry(
                    next_cred_task=next_cred_task,
                    retry_interval=(
                        min(retry_interval * (2 ** attempt), 30.0) * random.uniform(0.5, 1.5)
                        if last_error_response is not None and last_error_response.status_code == 429
                        else retry_interval
                    ),
                    refresh_credential_fast=refresh_credential_fast,
                    apply_cred_result=apply_cred_result,
                    log_prefix="[ANTIGRAVITY]",
                    stop_when_unavailable=last_error_response is not None and last_error_response.status_code == 429,
                )
                if not switched:
                    log.error("[ANTIGRAVITY] 重试时无可用凭证或令牌")
                    await record_billing_once(False, response=last_error_response if (
                        last_error_response is not None and last_error_response.status_code in (429, 503)
                    ) else None)
                    await _alert_all_accounts_unavailable_if_needed(
                        model_name, attempted_credentials
                    )
                    if last_error_response is not None and last_error_response.status_code in (429, 503):
                        return last_error_response
                    return Response(
                        content=json.dumps({"error": "当前无可用凭证"}),
                        status_code=500,
                        media_type="application/json"
                    )
                attempt += 1
                continue  # 重试

        except (CredentialSlotWaitTimeout, AccountUsageLimitReached) as exc:
            if admission is not None:
                admission.close()
            if slot_acquired:
                slot_acquired = False
                release_credential_slot(slot_holder)
                await release_dynamic_warmup_slot(slot_holder)
            await record_local_capture(slot_holder, model_name, reason=exc.rate_limit.reason)
            rate_limited_credentials.add(slot_holder)
            local_reason = str(getattr(exc.rate_limit, "reason", "") or "")
            if (
                used_alternate
                and local_reason in ("warmup_capacity", "account_usage_limit")
                and alternate_reselects < _MAX_ALTERNATE_RESELECTS
                and retry_config["retry_enabled"]
            ):
                # 换号选中的候选在本地准入被拒（养号小时预算/槽位）：
                # 换下一个候选，而不是把上游 503 原样透传给客户端。
                alternate_reselects += 1
                alternate_skip.clear()
                try:
                    candidate = await alternate_account(
                        credential_manager, "antigravity", model_name, slot_holder,
                        credential_data, retry_interval,
                        reason_out=alternate_skip,
                    )
                except Exception:
                    candidate = None
                if candidate:
                    if retry_trace is not None:
                        retry_trace.selected(candidate[0], model_name, reason=local_reason)
                    if await apply_cred_result(candidate):
                        max_retries = attempt + 1
                        attempt += 1
                        continue
                    if retry_trace is not None:
                        retry_trace.not_sent_reason(
                            apply_failure.get("reason") or "not_sendable"
                        )
                elif retry_trace is not None:
                    # 已经选过一次候选（只是没发出去），这里只补原因，
                    # 不能把状态退回 no_candidate。
                    retry_trace.not_sent_reason(
                        alternate_skip.get("reason") or local_reason
                    )
            if not used_alternate and exc.rate_limit.reason == "account_usage_limit":
                # A locally rejected candidate consumed no upstream attempt.
                if await refresh_credential_fast():
                    continue
            elif retry_config["retry_enabled"] and attempt < max_retries:
                log.info(
                    f"[PACING] 账号 {slot_holder} 本地槽位繁忙，尝试切换其他账号"
                )
                if await refresh_credential_fast():
                    attempt += 1
                    continue
            response = (
                last_error_response if used_alternate and last_error_response is not None
                else _credential_slot_backpressure_response(exc)
            )
            _fast_error_fallback(model_name, settings[0], response, "local_admission")
            await record_billing_once(False, response=response)
            return response
        except FirstOutputTimeoutError as exc:
            if next_model:
                exc.model = model_name
                raise
            await record_billing_once(False, status_code=504)
            return _first_output_timeout_response()
        except CapacityFallbackRequired:
            # 模型级容量 503 且配置了降级链：交给外层换模型重投，
            # 这一跳不能落进下面的通用异常处理（会被当成传输异常重试同模型）。
            raise
        except Exception as e:
            if is_detached():
                await _record_late_transport_failure(current_file, model_name, e)
                return

            if isinstance(e, (httpx.TransportError, ConnectionError, TimeoutError)):
                response = Response('{"error":"上游连接失败"}', status_code=502, media_type="application/json")
                _fast_error_fallback(model_name, settings[0], response, "transport_error")
                if model_name.startswith("gemini-4-") and isinstance(e, (httpx.TimeoutException, TimeoutError)):
                    await record_billing_once(False, status_code=504)
                    return _first_output_timeout_response()

            if last_error_response is not None and last_error_response.status_code in (403, 429):
                await record_billing_once(False, response=last_error_response)
                return last_error_response
            log.error(f"[ANTIGRAVITY] 非流式请求异常: {e}, 凭证: {current_file}")
            if attempt < max_retries:
                log.info(f"[ANTIGRAVITY] 异常后重试 (attempt {attempt + 2}/{max_retries + 1})...")
                await asyncio.sleep(retry_interval)
                attempt += 1
                continue
            else:
                # 所有重试都失败，返回最后一次的错误（如果有）或500错误
                log.error(f"[ANTIGRAVITY] 所有重试均失败，最后异常: {e}")
                if last_error_response:
                    await record_billing_once(False, response=last_error_response)
                    await _alert_all_accounts_unavailable_if_needed(
                        model_name, attempted_credentials
                    )
                    return _upstream_403_to_503(last_error_response)
                else:
                    await record_billing_once(False, status_code=500)
                    return Response(
                        content=json.dumps({"error": f"非流式请求异常: {str(e)}"}),
                        status_code=500,
                        media_type="application/json"
                    )
        finally:
            if admission is not None:
                admission.close()
            # 只有实际获取成功才归还，背压异常不能误释放其他请求的槽位
            if slot_acquired:
                release_credential_slot(slot_holder)
                await release_dynamic_warmup_slot(slot_holder)

    # 所有重试都失败，返回最后一次的原始错误（如果有）或500错误
    log.error("[ANTIGRAVITY] 所有重试均失败")
    if last_error_response:
        await record_billing_once(False, response=last_error_response)
        await _alert_all_accounts_unavailable_if_needed(
            model_name, attempted_credentials
        )
        return _upstream_403_to_503(last_error_response)
    else:
        await record_billing_once(False)
        return Response(
            content=json.dumps({"error": "所有重试均失败"}),
            status_code=500,
            media_type="application/json"
        )


# ==================== 模型和配额查询 ====================

# 轻量端点可降级的状态码：408/5xx 或连接异常时尝试下一个 host；其他 4xx 不降级
_HOST_FALLBACK_STATUSES = (408,)


async def _post_with_host_fallback(
    path: str,
    headers: Dict[str, str],
    json_body: Optional[Dict[str, Any]] = None,
    proxy_url: Any = ...,
    timeout: Optional[float] = None,
):
    """
    轻量端点三 host 降级 POST（sandbox → daily → prod，仅默认配置时启用）。

    遇到 408/5xx 或连接异常时按顺序尝试下一个 host；其他 4xx
    立即返回（不降级）。全部 host 连接异常时抛出最后一个异常；
    全部返回可降级状态码时返回最后一个响应，交给调用方按失败处理。
    """
    candidates = await get_antigravity_api_url_candidates()
    last_response = None
    last_exc: Optional[Exception] = None

    for base_url in candidates:
        url = f"{base_url}{path}"
        try:
            kwargs: Dict[str, Any] = {
                "url": url,
                "json": json_body if json_body is not None else {},
                "headers": headers,
                "proxy_url": proxy_url,
                "transport": "antigravity",
            }
            if timeout is not None:
                kwargs["timeout"] = timeout
            response = await post_async(**kwargs)
        except Exception as e:
            last_exc = e
            log.warning(
                f"[ANTIGRAVITY] {path} 请求 {base_url} 连接异常，尝试下一个 host: {type(e).__name__}: {e}"
            )
            continue

        if response.status_code in _HOST_FALLBACK_STATUSES or response.status_code >= 500:
            log.warning(
                f"[ANTIGRAVITY] {path} 请求 {base_url} 返回 {response.status_code}，尝试下一个 host"
            )
            last_response = response
            continue

        return response

    if last_response is not None:
        return last_response
    raise last_exc  # type: ignore[misc]


async def _post_image_generate(
    *,
    headers: Dict[str, str],
    json_body: Dict[str, Any],
    url: Optional[str] = None,
    proxy_url: Any = ...,
    timeout: float = 300.0,
    request_id: Optional[str] = None,
    credential_name: str = "",
    start_admission=None,
) -> ImageUpstreamResult:
    """Run image generation on the configured AGY host with capacity backoff."""
    if url:
        target_url = url
        host = url.split("://", 1)[-1].split("/", 1)[0]
    else:
        host = (await get_antigravity_api_url()).rstrip("/")
        target_url = f"{host}/v1internal:generateContent"
    attempts: List[ImageUpstreamAttempt] = []
    for capacity_attempt in range(IMAGE_CAPACITY_MAX_RETRIES + 1):
        usage_attempt = await begin_account_usage(credential_name)
        started = time.monotonic()
        try:
            if start_admission is not None:
                start_admission.started()
            response = await post_async(
                url=target_url,
                json=json_body,
                headers=headers,
                proxy_url=proxy_url,
                transport="antigravity",
                timeout=timeout,
            )
        except Exception as exc:
            elapsed = time.monotonic() - started
            attempts.append(
                ImageUpstreamAttempt(
                    host=host,
                    status_code=None,
                    elapsed_seconds=elapsed,
                    error=type(exc).__name__,
                )
            )
            log.warning(
                "[ANTIGRAVITY IMAGE] connection failed: "
                f"request_id={request_id or '-'}, host={host}, "
                f"elapsed={elapsed:.3f}s, error={type(exc).__name__}"
            )
            raise

        elapsed = time.monotonic() - started
        if usage_attempt and response.status_code not in (403, 429):
            await usage_attempt.confirm_response(response)
        attempts.append(
            ImageUpstreamAttempt(
                host=host,
                status_code=response.status_code,
                elapsed_seconds=elapsed,
            )
        )
        error_text = response.text if response.status_code != 200 else ""
        if response.status_code == 429 or not is_image_model_capacity_exhausted(response.status_code, error_text):
            return ImageUpstreamResult(response, host, tuple(attempts))
        if capacity_attempt >= IMAGE_CAPACITY_MAX_RETRIES:
            return ImageUpstreamResult(response, host, tuple(attempts))

        retry_delay = _image_capacity_retry_delay_seconds(response)
        log.warning(
            "[ANTIGRAVITY IMAGE] model capacity exhausted; retrying same host: "
            f"request_id={request_id or '-'}, host={host}, "
            f"retry_in={retry_delay:.3f}s, attempt={capacity_attempt + 1}/"
            f"{IMAGE_CAPACITY_MAX_RETRIES}"
        )
        await asyncio.sleep(retry_delay)

    raise RuntimeError("unreachable image generation retry state")


async def fetch_available_models() -> List[Dict[str, Any]]:
    """
    获取可用模型列表，返回符合 OpenAI API 规范的格式
    
    Returns:
        模型列表，格式为字典列表（用于兼容现有代码）
        
    Raises:
        返回空列表如果获取失败
    """
    # 获取凭证管理器和可用凭证
    cred_result = await credential_manager.get_valid_credential(mode="antigravity")
    if not cred_result:
        log.error("[ANTIGRAVITY] No valid credentials available for fetching models")
        return []

    current_file, credential_data = cred_result
    access_token = credential_data.get("access_token") or credential_data.get("token")
    project_id = credential_data.get("project_id")
    proxy_url = get_effective_proxy_url(credential_data)

    if not access_token:
        log.error(f"[ANTIGRAVITY] No access token in credential: {current_file}")
        return []

    if is_antigravity_business_credential(credential_data):
        # 1.5.32 业务账号的模型目录来自 businessaicode fetchConfig；本网关
        # 不在此处复刻 BAIC config 转换，直接返回已核验的目录基线，避免误打
        # consumer fetchAvailableModels（会返回 403 或错误配额）。
        from src.antigravity_model_catalog import get_model_ids

        current_timestamp = int(datetime.now(timezone.utc).timestamp())
        return [
            model_to_dict(Model(id=model_id, object="model", created=current_timestamp, owned_by="google"))
            for model_id in get_model_ids()
        ]

    # 构建请求头（沿用该账号画像，保持与生成请求同一份 UA）
    headers = build_antigravity_headers(
        access_token,
        credential_data=credential_data,
        credential_name=current_file,
    )

    try:
        # 使用 POST 请求获取模型列表（默认配置时按 sandbox → daily → prod 降级）
        response = await _post_with_host_fallback(
            "/v1internal:fetchAvailableModels",
            headers,
            json_body={"project": project_id} if project_id else {},
            proxy_url=proxy_url,
        )

        if response.status_code == 200:
            data = response.json()
            log.debug(f"[ANTIGRAVITY] Raw models response: {json.dumps(data, ensure_ascii=False)[:500]}")

            # 热更新模型目录（labels.model_enum 枚举名 / generationConfig 默认值）
            from src.antigravity_model_catalog import update_from_catalog
            from src.antigravity_quota_guard import update_quota_snapshot

            update_from_catalog(data.get("models"))
            update_quota_snapshot(current_file, data.get("models"))

            # 转换为 OpenAI 格式的模型列表，使用 Model 类
            model_list = []
            current_timestamp = int(datetime.now(timezone.utc).timestamp())

            if 'models' in data and isinstance(data['models'], dict):
                # 遍历模型字典
                for model_id in data['models'].keys():
                    model = Model(
                        id=model_id,
                        object='model',
                        created=current_timestamp,
                        owned_by='google'
                    )
                    model_list.append(model_to_dict(model))
            # 添加额外的 claude-sonnet-4-6-thinking 模型
            if "claude-sonnet-4-6" in data.get('models', {}):
                model = Model(
                    id='claude-sonnet-4-6-thinking',
                    object='model',
                    created=current_timestamp,
                    owned_by='google'
                )
                model_list.append(model_to_dict(model))
            # 添加额外的 claude-opus-4-6 模型
            if "claude-opus-4-6-thinking" in data.get('models', {}):
                claude_opus_model = Model(
                    id='claude-opus-4-6',
                    object='model',
                    created=current_timestamp,
                    owned_by='google'
                )
                model_list.append(model_to_dict(claude_opus_model))

            log.info(f"[ANTIGRAVITY] Fetched {len(model_list)} available models")
            return model_list
        else:
            log.error(f"[ANTIGRAVITY] Failed to fetch models: HTTP {response.status_code}")
            return []

    except Exception as e:
        import traceback
        log.error(f"[ANTIGRAVITY] Failed to fetch models: {e}")
        log.error(f"[ANTIGRAVITY] Traceback: {traceback.format_exc()}")
        return []


def _quota_summary_enabled() -> bool:
    """是否顺带调用 retrieveUserQuotaSummary 取 weekly/5h 分组额度。

    默认关闭：未验证账号调用会 403，且这是官方客户端只在上电时才发的探测，
    网关按需轮询会放大账号异常信号。
    """
    return (os.getenv("ANTIGRAVITY_QUOTA_SUMMARY_ENABLED", "0") or "").strip().lower() in {
        "1", "true", "yes", "on",
    }


async def _fetch_business_quota_status_groups(
    access_token: str,
    proxy_url: Any,
    project_id: str,
    credential_data: Mapping[str, Any],
    credential_name: Optional[str] = None,
) -> Optional[list]:
    """业务账号额度：GET /v1beta/projects/{project}/locations/{loc}:fetchQuotaStatus。"""
    base = (await get_antigravity_business_api_url()).rstrip("/")
    location = business_location(credential_data)
    url = (
        f"{base}/v1beta/projects/{quote(project_id, safe='')}"
        f"/locations/{quote(location, safe='')}:fetchQuotaStatus"
    )
    tier = business_user_tier(credential_data)
    if tier:
        url += "?" + urlencode({"entitlement.userTier": tier})
    headers = _business_request_headers(
        access_token, credential_data, credential_name, project_id
    )
    headers.pop("Content-Type", None)
    try:
        response = await get_async(
            url,
            headers=headers,
            timeout=30.0,
            proxy_url=proxy_url,
            transport="antigravity",
        )
    except Exception as exc:  # noqa: BLE001
        log.warning(f"[ANTIGRAVITY QUOTA] business fetchQuotaStatus error: {exc}")
        return None
    if response.status_code != 200:
        log.warning(
            f"[ANTIGRAVITY QUOTA] business fetchQuotaStatus failed "
            f"({response.status_code}): {response.text[:300]}"
        )
        return None
    try:
        data = response.json()
    except Exception as exc:  # noqa: BLE001
        log.warning(f"[ANTIGRAVITY QUOTA] business fetchQuotaStatus invalid JSON: {exc}")
        return None
    groups = data.get("groups") if isinstance(data, dict) else None
    if isinstance(groups, list):
        return groups
    log.warning(
        f"[ANTIGRAVITY QUOTA] business fetchQuotaStatus unexpected shape: {str(data)[:200]}"
    )
    return None


async def fetch_quota_info(
    access_token: str,
    proxy_url: Any = ...,
    project_id: Optional[str] = None,
    *,
    credential_data: Optional[Mapping[str, Any]] = None,
    credential_name: Optional[str] = None,
) -> Dict[str, Any]:
    """
    获取指定凭证的额度信息
    
    Args:
        access_token: Antigravity 访问令牌
        project_id: loadCodeAssist 返回并随凭证持久化的项目 ID
        
    Returns:
        包含额度信息的字典，格式为：
        {
            "success": True/False,
            "models": {
                "model_name": {
                    "remaining": 0.95,  # 缺 remainingFraction 时为 null（未知）
                    "unknown": False,   # remaining 为 null 时为 True
                    "resetTime": "12-20 10:30",
                    "resetTimeRaw": "2025-12-20T02:30:00Z"
                }
            },
            "groups": [  # retrieveUserQuotaSummary 的分组额度（weekly/5h 窗口），失败时为 None
                {
                    "displayName": "Gemini Models",
                    "description": "...",
                    "buckets": [
                        {"bucketId": "gemini-weekly", "window": "weekly",
                         "remainingFraction": 0.99, "resetTime": "...", "displayName": "Weekly Limit"}
                    ]
                }
            ],
            "error": "错误信息" (仅在失败时)
        }
    """

    project_id = (project_id or "").strip()
    if not project_id:
        return {
            "success": False,
            "error": "凭证缺少 Project ID，请先点击“检验”更新 Project ID",
        }

    headers = build_antigravity_headers(
        access_token,
        credential_data=credential_data,
        credential_name=credential_name,
    )

    try:
        if is_antigravity_business_credential(credential_data):
            # 1.5.32 修复：业务会话的额度请求不再发往 consumer 端点。
            groups = await _fetch_business_quota_status_groups(
                access_token,
                proxy_url,
                project_id,
                credential_data or {},
                credential_name,
            )
            if groups is None:
                return {
                    "success": False,
                    "error": "Business fetchQuotaStatus 请求失败",
                }
            return {
                "success": True,
                "models": {},
                "groups": groups,
            }

        # 默认配置时按 sandbox → daily → prod 降级
        response = await _post_with_host_fallback(
            "/v1internal:fetchAvailableModels",
            headers,
            json_body={"project": project_id},
            proxy_url=proxy_url,
            timeout=30.0,
        )

        if response.status_code == 200:
            data = response.json()
            log.debug(f"[ANTIGRAVITY QUOTA] Raw response: {json.dumps(data, ensure_ascii=False)[:500]}")

            quota_info = {}

            if 'models' in data and isinstance(data['models'], dict):
                for model_id, model_data in data['models'].items():
                    if isinstance(model_data, dict) and 'quotaInfo' in model_data:
                        quota = model_data['quotaInfo']
                        # 未验证/未授权账号的 quotaInfo 只有 resetTime，没有
                        # remainingFraction。缺字段必须保持“未知”，不能落成 0：
                        # 0 会被避让逻辑当成额度耗尽，也会在面板显示“已用尽”。
                        raw_remaining = quota.get('remainingFraction')
                        remaining = (
                            float(raw_remaining)
                            if isinstance(raw_remaining, (int, float))
                            else None
                        )
                        reset_time_raw = quota.get('resetTime', '')

                        # 转换为北京时间
                        reset_time_beijing = 'N/A'
                        if reset_time_raw:
                            try:
                                utc_date = datetime.fromisoformat(reset_time_raw.replace('Z', '+00:00'))
                                # 转换为北京时间 (UTC+8)
                                from datetime import timedelta
                                beijing_date = utc_date + timedelta(hours=8)
                                reset_time_beijing = beijing_date.strftime('%m-%d %H:%M')
                            except Exception as e:
                                log.warning(f"[ANTIGRAVITY QUOTA] Failed to parse reset time: {e}")

                        quota_info[model_id] = {
                            "remaining": remaining,
                            "unknown": remaining is None,
                            "resetTime": reset_time_beijing,
                            "resetTimeRaw": reset_time_raw
                        }

            # 分组额度（weekly/5h 窗口）来自另一条 RPC（retrieveUserQuotaSummary）。
            # 该接口对未验证账号直接 403，且属于官方客户端启动时才发的探测调用；
            # 默认不再顺带请求，需要 weekly 视图时用
            # ANTIGRAVITY_QUOTA_SUMMARY_ENABLED=1 显式开启。
            quota_groups = None
            if _quota_summary_enabled():
                quota_groups = await _fetch_quota_summary_groups(
                    headers,
                    proxy_url,
                    project_id=project_id,
                )

            return {
                "success": True,
                "models": quota_info,
                "groups": quota_groups
            }
        else:
            log.error(f"[ANTIGRAVITY QUOTA] Failed to fetch quota: HTTP {response.status_code}")
            return {
                "success": False,
                "error": f"API返回错误: {response.status_code}"
            }

    except Exception as e:
        import traceback
        log.error(f"[ANTIGRAVITY QUOTA] Failed to fetch quota: {e}")
        log.error(f"[ANTIGRAVITY QUOTA] Traceback: {traceback.format_exc()}")
        return {
            "success": False,
            "error": str(e)
        }


# loadCodeAssist paidTier 的「免费基础档」档位名。
# 2026-11-21 之后 Google 才开始给免费账号回填 paidTier（id="free-tier"，
# name="Antigravity Starter Quota"）；其 upgradeSubscriptionText 明确写着
# "Free users and Google AI Plus users receive the minimum base limits"。
# 也就是说这是免费档的正式档位名，不是「刚刚被降档」的事件标记——任何没有
# Google AI Pro 订阅的账号都会返回它，把它直接当降档会让所有免费号集体告警。
#
# 2026-12-01 生产实测（47.88.89.58）：Google AI Plus 订阅同样复用
# name="Antigravity Starter Quota"，只把 id 换成 "g1-plus-tier"。名字里没有
# pro/ultra 字样，若只按名字归类会把付费的 Plus 账号打成 free，所以 id 表
# 必须先命中；plus 是和 pro/ultra 同级的付费档。
# IDs from loadCodeAssist.paidTier. standard-tier has a different meaning in currentTier.
ANTIGRAVITY_PAID_TIER_KINDS = {
    "free-tier": "free",
    "g1-free-tier": "free",
    "g1-plus-tier": "paid",
    "g1-pro-tier": "paid",
    "helium-tier": "paid",
    "standard-tier": "paid",
    "g1-ultra-tier": "paid",
    # 1.5.31 新增的 Gemini Business（Ultra for Business）paidTier。
    "ws-ai-ultra-business-tier": "paid",
    # Workspace/Gemini Business 与 Google Cloud 付费档在客户端里出现过的 ID。
    "ws-gemini-teams-standard-tier": "paid",
    "ws-gemini-teams-premium-tier": "paid",
    "ws-paygo-standard-tier": "paid",
    "ws-paygo-starter-tier": "paid",
    "teams-premium-tier": "paid",
    "gcp-ge-plus-tier": "paid",
    "gdp-premium-tier": "paid",
}
# 库内 tier 快照属于付费档的取值。
# 注意：tier 列在 sqlite/psql/mongo 三套存储里都是 DEFAULT 'pro'，导入期未能
# 判定档位时也会落 pro。因此它不能当作「该账号曾经有付费订阅」的证据，只能
# 用来提示「库内快照与实时档位不一致」。
ANTIGRAVITY_PAID_TIER_VALUES = frozenset({"plus", "pro", "ultra"})


def classify_paid_tier(tier_id: Any, tier_name: Any) -> str:
    """把 loadCodeAssist 的 paidTier 归类为 free / paid / unknown。

    paidTier 反映账号的订阅商品，与 currentTier（Antigravity 生效档）不是
    同一层字段：实测付费账号返回 paidTier=g1-pro-tier 时 currentTier 仍可能
    是 free-tier。因此判据以 id 优先、name 兜底，且先判免费档再判付费档。

    Google AI Plus（id=g1-plus-tier）与免费档共用 name="Antigravity Starter
    Quota"，所以 id 不在表内时不能只看名字；"plus" 词面同样按付费处理。
    """
    product_id = str(tier_id or "").strip().lower()
    if product_id in ANTIGRAVITY_PAID_TIER_KINDS:
        return ANTIGRAVITY_PAID_TIER_KINDS[product_id]
    for label in (tier_name, product_id):
        words = str(label or "").lower().replace("-", " ").split()
        if "starter quota" in " ".join(words) or words == ["free", "tier"]:
            return "free"
        if "pro" in words or "ultra" in words or "plus" in words:
            return "paid"
    return "unknown"


async def fetch_paid_tier_info(
    access_token: str,
    proxy_url: Any = ...,
    *,
    credential_data: Optional[Mapping[str, Any]] = None,
    credential_name: Optional[str] = None,
    stored_tier: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """
    调用 v1internal:loadCodeAssist 获取账号实时付费档位（paidTier）。

    背景：凭证库持久化的 tier 是导入时快照，且存储层对未判定的 tier 默认
    落 "pro"；实时 paidTier 才能说明账号当前有没有付费订阅。额度查询时顺带
    校准。

    stored_tier 为库内快照，只用于提示两边不一致；它不能作为「曾被降档」的
    证据（tier 列 DEFAULT 'pro'，未判定的账号同样落 pro），所以本函数不输出
    「已降档」结论，只给出实时档位分类与 snapshot_conflict 标记。

    Returns:
        {"id", "name", "kind", "snapshot_conflict", "stored_tier"}；kind 为
        free/paid/unknown。请求失败或响应中没有 paidTier 时返回 None
        （best-effort，不影响额度查询）。
    """
    try:
        headers = build_antigravity_headers(
            access_token,
            credential_data=credential_data,
            credential_name=credential_name,
        )
        response = await _post_with_host_fallback(
            "/v1internal:loadCodeAssist",
            headers,
            json_body={"metadata": {"ideType": "ANTIGRAVITY"}},
            proxy_url=proxy_url,
            timeout=30.0,
        )
        if response.status_code != 200:
            log.warning(
                f"[ANTIGRAVITY TIER] loadCodeAssist failed ({response.status_code}): {response.text[:200]}"
            )
            return None

        data = response.json()
        paid_tier = data.get("paidTier")
        if not isinstance(paid_tier, dict):
            return None
        tier_id = paid_tier.get("id")
        name = paid_tier.get("name")
        if not tier_id and not name:
            return None

        kind = classify_paid_tier(tier_id, name)
        stored = str(stored_tier or "").strip().lower() or None
        # 快照付费档 vs 实时免费档：只提示不一致，不断言降档（见 docstring）。
        snapshot_conflict = kind == "free" and stored in ANTIGRAVITY_PAID_TIER_VALUES
        if kind == "free":
            log.debug(
                f"[ANTIGRAVITY TIER] 实时档位 free-tier（{name or tier_id}，库内 tier={stored}，"
                f"快照冲突={snapshot_conflict}）"
            )
        # 客户端 bootstrap 序列（fetchAdminControls / aicode:fetchConfig）。
        # 真实客户端启动时会先打这两类端点；按账号每天一次去重，best-effort。
        try:
            from src.antigravity_client_bootstrap import bootstrap_account_session

            await bootstrap_account_session(
                credential_name=credential_name or "",
                access_token=access_token,
                project_id=str((credential_data or {}).get("project_id") or ""),
                proxy_url=proxy_url,
                credential_data=dict(credential_data or {}),
            )
        except Exception as exc:  # noqa: BLE001 - bootstrap 不得影响档位查询
            log.debug(f"[ANTIGRAVITY TIER] bootstrap 跳过: {type(exc).__name__}: {exc}")
        return {
            "id": tier_id,
            "name": name,
            "kind": kind,
            "snapshot_conflict": snapshot_conflict,
            "stored_tier": stored,
        }
    except Exception as e:
        log.warning(f"[ANTIGRAVITY TIER] loadCodeAssist error: {e}")
        return None


async def _fetch_quota_summary_groups(
    headers: Dict[str, str],
    proxy_url: Any = ...,
    project_id: Optional[str] = None,
) -> Optional[list]:
    """
    调用 v1internal:retrieveUserQuotaSummary 获取分组额度（Gemini 组 / Claude+GPT 组，
    每组含 weekly 和 5h 两个窗口 bucket）。

    fetchAvailableModels 的 quotaInfo 只反映 5h 窗口，weekly 限额只能从这里拿到。
    best-effort：任何失败都返回 None，不影响主额度查询。
    默认配置时按 sandbox → daily → prod 降级。
    """
    try:
        response = await _post_with_host_fallback(
            "/v1internal:retrieveUserQuotaSummary",
            headers,
            json_body={"project": project_id} if project_id else {},
            proxy_url=proxy_url,
            timeout=30.0,
        )
        if response.status_code == 200:
            data = response.json()
            groups = data.get("groups")
            if isinstance(groups, list):
                return groups
            log.warning(f"[ANTIGRAVITY QUOTA] retrieveUserQuotaSummary: unexpected response shape: {str(data)[:200]}")
        else:
            log.warning(
                f"[ANTIGRAVITY QUOTA] retrieveUserQuotaSummary failed ({response.status_code}): {response.text[:300]}"
            )
    except Exception as e:
        log.warning(f"[ANTIGRAVITY QUOTA] retrieveUserQuotaSummary error: {e}")
    return None


# ==================== 冷却对账（配额恢复自动清冷却） ====================

# 瞬时限流（429 但未携带配额重置时间）的默认短冷却秒数
RATE_LIMIT_DEFAULT_COOLDOWN_SECONDS = 60
# 容量型 503 的软降权：把这个号在轮转队列里往后挪几步，不做冷却、不禁用。
# 账号仍会被选中，只是不会再连着被同一个号反复撞上容量窗口。
ANTIGRAVITY_CAPACITY_DEMOTE_STEPS = 2

async def _demote_capacity_account(credential_name: str) -> None:
    """容量型 503 的软降权：让这个号在轮转队列里排到后面几位。

    不写冷却、不禁用、不动其他模型；失败也绝不能影响当前请求。
    """
    demote = getattr(credential_manager, "demote_antigravity_rotation", None)
    if demote is None or not credential_name:
        return
    try:
        await demote(credential_name, steps=ANTIGRAVITY_CAPACITY_DEMOTE_STEPS)
    except Exception as exc:  # noqa: BLE001 - 降权失败不能打断重试路径
        log.warning(
            f"[ANTIGRAVITY] 容量 503 降权失败 {credential_name}: "
            f"{type(exc).__name__}: {exc}"
        )


async def _resolve_error_cooldown(
    status_code: int,
    error_body: Optional[str],
    credential_name: Optional[str] = None,
    headers: Optional[Mapping[str, str]] = None,
) -> Optional[float]:
    """取正文配额重置与 Retry-After 中较晚的有效未来时间。

    Retry-After 支持非负整数秒和 HTTP-date；无有效上游时间的 429
    （包括 INSUFFICIENT_G1_CREDITS_BALANCE）沿用 60s→300s 连击冷却。
    503 没有有效上游时间时仍不设置冷却。
    """
    now = time.time()
    cooldown_until = None
    if error_body:
        try:
            deadline = await parse_and_log_cooldown(error_body, mode="antigravity")
            if (
                isinstance(deadline, (int, float))
                and not isinstance(deadline, bool)
                and math.isfinite(deadline)
                and deadline > now
            ):
                cooldown_until = deadline
        except Exception:
            pass

    if headers:
        try:
            value = next(
                (value for key, value in headers.items() if key.lower() == "retry-after"),
                "",
            ).strip()
            if value and value.isascii() and value.isdigit():
                deadline = now + float(value)
            else:
                date = parsedate_to_datetime(value)
                if date.tzinfo is None:
                    date = date.replace(tzinfo=timezone.utc)
                deadline = date.timestamp()
            if math.isfinite(deadline) and deadline > now:
                cooldown_until = max(cooldown_until or deadline, deadline)
        except (AttributeError, TypeError, ValueError, OverflowError):
            # 无效/过期上游时间不能抑制原有退避，也不能覆盖正文中的有效时间。
            pass

    if cooldown_until is None and status_code == 429:
        if credential_name:
            from src.antigravity_pacing import transient_429_cooldown

            cooldown_until = transient_429_cooldown(credential_name)
        else:
            cooldown_until = time.time() + RATE_LIMIT_DEFAULT_COOLDOWN_SECONDS
        marker = (
            f"（包含 {CREDITS_EXHAUSTED_MARKER}）"
            if error_body and CREDITS_EXHAUSTED_MARKER in error_body
            else ""
        )
        log.info(
            f"[ANTIGRAVITY] 429{marker} 未携带明确配额重置时间，按瞬时限流处理，"
            f"冷却至 {datetime.fromtimestamp(cooldown_until).strftime('%H:%M:%S')}"
            + (f"（凭证 {credential_name}）" if credential_name else "")
        )

    return cooldown_until


def model_quota_group(model_name: str) -> str:
    """
    模型所属的配额组。Antigravity 的额度按组共享（retrieveUserQuotaSummary）：
    - "gemini" 组：gemini 全系（含 tab_/chat_ 等内部模型）
    - "3p" 组：Claude 和 GPT 模型
    """
    m = (model_name or "").lower()
    if "claude" in m or "gpt" in m:
        return "3p"
    return "gemini"


def _group_window_remaining(groups: Optional[list], window: str) -> Dict[str, float]:
    """从 retrieveUserQuotaSummary 的 groups 中提取各组指定窗口的剩余比例。"""
    remaining: Dict[str, float] = {}
    if not groups:
        return remaining
    for group in groups:
        if not isinstance(group, dict):
            continue
        for bucket in group.get("buckets") or []:
            if not isinstance(bucket, dict) or bucket.get("window") != window:
                continue
            bucket_id = str(bucket.get("bucketId", "")).lower()
            group_key = "3p" if bucket_id.startswith("3p") else "gemini"
            fraction = bucket.get("remainingFraction")
            if isinstance(fraction, (int, float)):
                remaining[group_key] = max(remaining.get(group_key, 0.0), float(fraction))
    return remaining


# 冷却剩余时长超过该阈值时，视为上游明确给出的周配额重置
# （429 携带 quotaResetDelay/quotaResetTimeStamp，如 image 模型的 128h）。
LONG_COOLDOWN_WEEKLY_THRESHOLD_SECONDS = 24 * 3600


def _model_quota_window_rolled_over(model_quota: Any, now: float) -> bool:
    """该模型自身的配额窗口是否已经翻页（resetTimeRaw 早于当前时间）。

    只认 fetchAvailableModels 返回的该模型 quotaInfo.resetTimeRaw。解析不到时间、
    字段缺失或格式不认识时一律返回 False —— 长冷却宁可多留一会，也不能凭组窗口
    或满血比例把它清掉，否则会回到「清冷却 → 再请求 → 又 429」的抖动。
    """
    if not isinstance(model_quota, dict):
        return False
    raw = model_quota.get("resetTimeRaw")
    if not isinstance(raw, str) or not raw.strip():
        return False
    try:
        parsed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return False
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    try:
        return parsed.timestamp() <= float(now)
    except (TypeError, ValueError, OverflowError):
        return False


async def reconcile_model_cooldowns_with_quota(
    backend: Any,
    filename: str,
    model_cooldowns: Dict[str, float],
    models: Dict[str, Any],
    groups: Optional[list],
    mode: str = "antigravity",
) -> int:
    """
    配额恢复后自动清理残留的模型冷却。

    背景：额度是按组共享的，但冷却是按「凭证 × 模型」记录的。高并发下某个
    模型吃到 429（可能只是瞬时限流）后会被长期标记冷却，即使同组额度早已恢复。
    当配额查询显示该模型所属组的 5h 窗口还有剩余（或该模型自身 quotaInfo 有剩余）时，
    认为冷却是过期的，直接清除。

    长冷却（剩余时长 > LONG_COOLDOWN_WEEKLY_THRESHOLD_SECONDS，即上游 429 明确给出
    周配额重置时间的情形）只以「该模型自己的重置时间已过」为清除依据：
    fetchAvailableModels 的 quotaInfo 和 groups 的 5h bucket 在周额度仍耗尽时
    会显示满血（窗口已重置但周限额未重置），用它们清冷却会造成
    「清冷却 → 再请求 → 又 429 → 再长冷却」的抖动。

    组 weekly bucket 同样不能作为长冷却的依据：图片模型（gemini-3.1-flash-image）
    有自己独立的 128h 额度桶，组 weekly 在图片额度耗尽时照样显示 100% 剩余。
    实测 2026-11-26 22:49:52 写下的图片模型冷却，37 秒后就被「gemini 组 weekly
    剩余 100%」清掉，随后同一批 free 账号继续 429。上游明确给出的 reset 截止时间
    因此具有最高优先级，只等它自然到期（或面板手动解除）。

    Returns:
        清除的冷却数量
    """
    if not model_cooldowns or not hasattr(backend, "set_model_cooldown"):
        return 0

    group_5h_remaining = _group_window_remaining(groups, "5h")
    now = time.time()
    cleared = 0

    for model_name in list(model_cooldowns.keys()):
        group_key = model_quota_group(model_name)

        cooldown_until = model_cooldowns.get(model_name)
        is_long_cooldown = (
            isinstance(cooldown_until, (int, float))
            and cooldown_until - now > LONG_COOLDOWN_WEEKLY_THRESHOLD_SECONDS
        )

        if is_long_cooldown:
            # 上游给了明确的额度重置时间：只有该模型自己的配额窗口已经翻页
            # （resetTimeRaw 早于当前时间）才算冷却过期，组窗口与 quotaInfo 一律不采信。
            if not _model_quota_window_rolled_over(models.get(model_name), now):
                continue
            reason_label = f"{model_name} 自身额度窗口已翻页"
        else:
            # 组额度（retrieveUserQuotaSummary，权威数据源）
            remaining = group_5h_remaining.get(group_key)

            # 组数据缺失时回落到该模型自身的 quotaInfo（fetchAvailableModels）
            if remaining is None:
                model_quota = models.get(model_name)
                if isinstance(model_quota, dict):
                    value = model_quota.get("remaining")
                    if isinstance(value, (int, float)):
                        remaining = float(value)

            if remaining is None or not remaining > 0:
                continue
            reason_label = f"{group_key} 组 5h 窗口剩余 {remaining:.2%}"

        try:
            await backend.set_model_cooldown(filename, model_name, None, mode=mode)
            cleared += 1
            log.info(
                f"[ANTIGRAVITY] 配额已恢复（{reason_label}），"
                f"清除过期冷却: {filename} / {model_name}"
            )
        except Exception as e:
            log.warning(f"[ANTIGRAVITY] 清除模型冷却失败 {filename}/{model_name}: {e}")

    return cleared
