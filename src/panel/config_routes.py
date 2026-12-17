"""
配置路由模块 - 处理 /config/* 相关的HTTP请求
"""

import asyncio
from typing import Literal
from pydantic import BaseModel, Field

import math
import os

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse

import config
from log import log
from src.storage.main_config import main_backend
from src.keeplive import keepalive_service
from src.models import ConfigSaveRequest
from src.storage_adapter import get_storage_adapter
from src.utils import verify_panel_token
from .utils import get_env_locked_keys
from src.capture_config import CAPTURE_FIELDS, capture_settings, validate_capture_value


# 创建路由器
router = APIRouter(prefix="/config", tags=["config"])


class SystemObfuscationPreviewRequest(BaseModel):
    text: str = Field(max_length=20000)
    mode: Literal['off', 'full', 'protected']


@router.post('/system-obfuscation/preview')
async def preview_system_obfuscation(request: SystemObfuscationPreviewRequest, token: str = Depends(verify_panel_token)):
    from src.converter.protected_leet import declares_structured_output, detect_client_profile, protected_system_parts
    profile = detect_client_profile(request.text)
    text = request.text
    decoder = ''
    client_text = text
    if request.mode != 'off':
        parts = protected_system_parts(
            [{'text': text}], [], profile, protect_technical=request.mode == 'protected',
            structured_output=declares_structured_output(text))
        text = '\n'.join(part['text'] for part in parts)
        if len(parts) > 1:
            decoder = parts[0]['text']
            client_text = '\n'.join(part['text'] for part in parts[1:])
    return JSONResponse({'profile': profile, 'text': text, 'client_text': client_text, 'decoder': decoder},
                        headers={'Cache-Control': 'no-store'})


@router.get("/get")
async def get_config(token: str = Depends(verify_panel_token)):
    """获取当前配置"""
    try:


        # 读取当前配置（包括环境变量和TOML文件中的配置）
        current_config = {}

        # 基础配置
        current_config["code_assist_endpoint"] = await config.get_code_assist_endpoint()
        current_config["credentials_dir"] = await config.get_credentials_dir()
        current_config["proxy"] = await config.get_proxy_config() or ""

        # 代理端点配置
        current_config["oauth_proxy_url"] = await config.get_oauth_proxy_url()
        current_config["googleapis_proxy_url"] = await config.get_googleapis_proxy_url()
        current_config["resource_manager_api_url"] = await config.get_resource_manager_api_url()
        current_config["service_usage_api_url"] = await config.get_service_usage_api_url()
        current_config["antigravity_api_url"] = await config.get_antigravity_api_url()

        # 远程图片内联策略（来源 IP 白名单）
        current_config["remote_image_inline_mode"] = await config.get_remote_image_inline_mode()
        current_config["remote_image_inline_ips"] = await config.get_remote_image_inline_ips()
        current_config["remote_image_inline_trust_forwarded"] = (
            await config.get_remote_image_inline_trust_forwarded()
        )

        # 自动封禁配置
        current_config["auto_ban_enabled"] = await config.get_auto_ban_enabled()
        current_config["auto_ban_error_codes"] = await config.get_auto_ban_error_codes()

        # 429重试配置
        current_config["text_account_retry_status_codes"] = await config.get_text_account_retry_status_codes()
        current_config["retry_429_max_retries"] = await config.get_retry_429_max_retries()
        current_config["retry_429_enabled"] = await config.get_retry_429_enabled()
        current_config["retry_429_interval"] = await config.get_retry_429_interval()
        # 侧车传输层失败（上游未应答）的短冷却窗口 + 最近留痕，供设置页直接查看
        current_config["antigravity_relay_hold_seconds"] = await config.get_antigravity_relay_hold_seconds()
        try:
            storage_adapter = await get_storage_adapter()
            current_config["relay_failures"] = await storage_adapter.list_antigravity_relay_failures(
                limit=20, window_seconds=86400
            )
        except Exception as exc:  # noqa: BLE001 - 观测数据缺失不能挡住配置读取
            log.debug(f"读取传输层失败留痕失败: {exc}")
            current_config["relay_failures"] = {"items": [], "buckets": [], "total_in_window": 0,
                                                "window_seconds": 86400}
        # 抗截断配置
        current_config["anti_truncation_max_attempts"] = await config.get_anti_truncation_max_attempts()

        # 敏感词替换配置
        current_config["sensitive_word_replace_enabled"] = await config.get_sensitive_word_replace_enabled()
        current_config["sensitive_word_replace_rules"] = await config.get_sensitive_word_replace_rules()
        current_config["sensitive_word_filter_mode"] = await config.get_sensitive_word_filter_mode()
        current_config["sensitive_word_use_default_keywords"] = await config.get_sensitive_word_use_default_keywords()
        current_config["system_prompt_append"] = await config.get_system_prompt_append()
        current_config["antigravity_system_prompt_enabled"] = await config.get_antigravity_system_prompt_enabled()
        current_config["antigravity_system_as_user_enabled"] = await config.get_antigravity_system_as_user_enabled()
        current_config["antigravity_official_tool_alignment_enabled"] = await config.get_antigravity_official_tool_alignment_enabled()
        current_config["antigravity_system_vowel_obfuscation_enabled"] = await config.get_antigravity_system_vowel_obfuscation_enabled()
        current_config["antigravity_system_obfuscation_mode"] = await config.get_antigravity_system_obfuscation_mode()

        current_config["prompt_fusion_enabled"] = await config.get_config_value("prompt_fusion_enabled", False)
        current_config["prompt_fusion_accounts"] = await config.get_config_value("prompt_fusion_accounts", {})

        # 兼容性配置
        current_config["compatibility_mode_enabled"] = await config.get_compatibility_mode_enabled()

        # 思维链返回配置
        current_config["return_thoughts_to_frontend"] = await config.get_return_thoughts_to_frontend()

        # 模型思考策略（全局；密钥级 thinking_policy 可覆盖）
        current_config["model_thinking_policy"] = await config.get_model_thinking_policy()

        # Antigravity流式转非流式配置
        current_config["antigravity_stream2nostream"] = await config.get_antigravity_stream2nostream()
        current_config["antigravity_switch_credential_enabled"] = await config.get_antigravity_switch_credential_enabled()

        # 全池闸门与静默窗口（2026-11-20：极端负载下保证任务跑得完）
        current_config["antigravity_fleet_enabled"] = await config.get_antigravity_fleet_enabled()
        current_config["antigravity_fleet_inflight"] = await config.get_antigravity_fleet_inflight()
        current_config["antigravity_fleet_rpm"] = await config.get_antigravity_fleet_rpm()
        current_config["antigravity_fleet_wait_seconds"] = await config.get_antigravity_fleet_wait_seconds()
        current_config["antigravity_dormant_enabled"] = await config.get_antigravity_dormant_enabled()
        current_config["antigravity_dormant_hours"] = await config.get_antigravity_dormant_hours()

        # Antigravity hub 轨迹指纹（UA 版本/CL，2026-10-21 起）
        current_config["antigravity_hub_version"] = await config.get_antigravity_hub_version()
        current_config["antigravity_hub_cl"] = await config.get_antigravity_hub_cl()
        current_config["antigravity_cli_surface"] = await config.get_antigravity_cli_surface()

        # Antigravity 请求节奏与 429 治理（2026-10-21 起）
        current_config["antigravity_pacing_enabled"] = await config.get_antigravity_pacing_enabled()
        current_config["antigravity_pacing_base_ms"] = await config.get_antigravity_pacing_base_ms()
        current_config["antigravity_pacing_min_interval_seconds"] = await config.get_antigravity_pacing_min_interval_seconds()
        current_config["antigravity_pacing_max_interval_seconds"] = await config.get_antigravity_pacing_max_interval_seconds()
        current_config["antigravity_pacing_jitter_pct"] = await config.get_antigravity_pacing_jitter_pct()
        current_config["antigravity_pacing_concurrency"] = await config.get_antigravity_pacing_concurrency()
        current_config["antigravity_pacing_slot_wait_seconds"] = await config.get_antigravity_pacing_slot_wait_seconds()
        current_config["antigravity_quota_guard_enabled"] = await config.get_antigravity_quota_guard_enabled()
        current_config["antigravity_quota_guard_threshold"] = await config.get_antigravity_quota_guard_threshold()

        # Antigravity 动态养号：新号是否自动进 L0（2026-11-30 起默认开启）

        # Antigravity 403封禁账号定期复检配置
        current_config["antigravity_403_recheck_enabled"] = await config.get_antigravity_403_recheck_enabled()
        current_config["antigravity_403_recheck_interval"] = await config.get_antigravity_403_recheck_interval()

        # Antigravity 文本模型降级链
        current_config["antigravity_model_fallback_chain"] = ",".join(
            await config.get_antigravity_model_fallback_chain()
        )
        current_config["antigravity_ttft_fallback_seconds"] = (
            await config.get_antigravity_ttft_fallback_seconds()
        )

        # 保活配置
        current_config["keepalive_url"] = await config.get_keepalive_url()
        current_config["keepalive_interval"] = await config.get_keepalive_interval()

        # 钉钉 Webhook 频率告警配置（SQLite 优先于 .env）
        current_config["dingtalk_webhook_url"] = await config.get_dingtalk_webhook_url()
        current_config["dingtalk_alert_status_codes"] = await config.get_dingtalk_alert_status_codes()
        current_config["dingtalk_alert_window_minutes"] = await config.get_dingtalk_alert_window_minutes()
        current_config["dingtalk_alert_threshold"] = await config.get_dingtalk_alert_threshold()
        current_config["dingtalk_alert_cooldown_minutes"] = await config.get_dingtalk_alert_cooldown_minutes()
        current_config["dingtalk_alert_template"] = await config.get_dingtalk_alert_template()
        current_config["dingtalk_all_accounts_alert_enabled"] = await config.get_dingtalk_all_accounts_alert_enabled()
        current_config["dingtalk_alert_enabled"] = await config.get_dingtalk_alert_enabled()
        current_config["dingtalk_all_accounts_alert_cooldown_minutes"] = await config.get_dingtalk_all_accounts_alert_cooldown_minutes()
        current_config["dingtalk_all_accounts_alert_template"] = await config.get_dingtalk_all_accounts_alert_template()

        # 调用监控配置
        current_config["call_records_retention_days"] = await config.get_call_records_retention_days()

        # 服务器配置
        current_config["host"] = await config.get_server_host()
        current_config["port"] = await config.get_server_port()
        current_config["api_password"] = await config.get_api_password()
        current_config["panel_password"] = await config.get_panel_password()
        current_config["password"] = await config.get_server_password()

        # 从存储系统读取配置
        storage_adapter = await get_storage_adapter()
        storage_config = await storage_adapter.get_all_config()

        # 获取环境变量锁定的配置键
        env_locked_keys = get_env_locked_keys()

        # 合并存储系统配置（不覆盖环境变量）
        for key, value in storage_config.items():
            if key not in env_locked_keys:
                current_config[key] = value

        from src.antigravity_usage import CONFIG_KEY as ACCOUNT_USAGE_CONFIG, DEFAULT_USAGE_LIMITS, validate_usage_settings
        current_config[ACCOUNT_USAGE_CONFIG] = validate_usage_settings(
            current_config.get(ACCOUNT_USAGE_CONFIG, DEFAULT_USAGE_LIMITS)
        )
        current_config.update(capture_settings())
        webhook_source = (
            main_backend() if storage_config.get("dingtalk_webhook_url") is not None else
            "environment" if os.getenv("DINGTALK_WEBHOOK_URL", "").strip() else "unset"
        )
        return JSONResponse(content={"config": current_config, "env_locked": list(env_locked_keys),
                                     "webhook_source": webhook_source, "capture_schema": CAPTURE_FIELDS,
                                     "account_usage_defaults": DEFAULT_USAGE_LIMITS})

    except Exception as e:
        log.error(f"获取配置失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/relay-failures")
async def get_relay_failures(
    limit: int = 20,
    window_seconds: float = 86400,
    token: str = Depends(verify_panel_token),
):
    """侧车传输层失败留痕：最近记录 + 按 tag 计数（面板设置页刷新用）。"""
    storage_adapter = await get_storage_adapter()
    payload = await storage_adapter.list_antigravity_relay_failures(
        limit=limit, window_seconds=window_seconds
    )
    payload["hold_seconds"] = await config.get_antigravity_relay_hold_seconds()
    return JSONResponse(payload, headers={"Cache-Control": "no-store"})


@router.post("/save")
async def save_config(request: ConfigSaveRequest, token: str = Depends(verify_panel_token)):
    """保存配置"""
    try:

        new_config = request.config

        for key in new_config:
            if key.startswith("request_capture_"):
                if key not in CAPTURE_FIELDS:
                    raise HTTPException(400, f"未知采集配置: {key}")
                try:
                    new_config[key] = validate_capture_value(key, new_config[key])
                except ValueError as exc:
                    raise HTTPException(400, str(exc)) from exc

        from src.prompt_fusion import validate_settings
        try:
            validate_settings(new_config)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

        from src.antigravity_usage import CONFIG_KEY as ACCOUNT_USAGE_CONFIG, validate_usage_settings
        if ACCOUNT_USAGE_CONFIG in new_config:
            try:
                new_config[ACCOUNT_USAGE_CONFIG] = validate_usage_settings(new_config[ACCOUNT_USAGE_CONFIG])
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc

        from src.image_inline_policy import InlinePolicyError, validate_settings as validate_inline_policy
        try:
            validate_inline_policy(new_config)
        except InlinePolicyError as exc:
            raise HTTPException(400, str(exc)) from exc

        log.debug(f"收到的配置数据: {list(new_config.keys())}")

        # 验证配置项
        if "text_account_retry_status_codes" in new_config:
            from src.api.text_retry import parse_status_codes

            try:
                new_config["text_account_retry_status_codes"] = parse_status_codes(
                    new_config["text_account_retry_status_codes"]
                )
            except (TypeError, ValueError) as exc:
                raise HTTPException(400, str(exc)) from exc

        if "retry_429_max_retries" in new_config:
            if (
                not isinstance(new_config["retry_429_max_retries"], int)
                or new_config["retry_429_max_retries"] < 0
            ):
                raise HTTPException(status_code=400, detail="最大429重试次数必须是大于等于0的整数")

        if "antigravity_relay_hold_seconds" in new_config:
            try:
                relay_hold = int(new_config["antigravity_relay_hold_seconds"])
                if relay_hold < 0 or relay_hold > 3600:
                    raise ValueError
                new_config["antigravity_relay_hold_seconds"] = relay_hold
            except (TypeError, ValueError):
                raise HTTPException(
                    status_code=400,
                    detail="传输抖动冷却必须是0-3600之间的整数秒（0 表示不冷却）",
                )

        if "retry_429_enabled" in new_config:
            if not isinstance(new_config["retry_429_enabled"], bool):
                raise HTTPException(status_code=400, detail="429重试开关必须是布尔值")

        # 验证新的配置项
        if "retry_429_interval" in new_config:
            try:
                interval = float(new_config["retry_429_interval"])
                if interval < 0.01 or interval > 10:
                    raise HTTPException(status_code=400, detail="429重试间隔必须在0.01-10秒之间")
            except (ValueError, TypeError):
                raise HTTPException(status_code=400, detail="429重试间隔必须是有效的数字")

        if "anti_truncation_max_attempts" in new_config:
            if (
                not isinstance(new_config["anti_truncation_max_attempts"], int)
                or new_config["anti_truncation_max_attempts"] < 1
                or new_config["anti_truncation_max_attempts"] > 10
            ):
                raise HTTPException(
                    status_code=400, detail="抗截断最大重试次数必须是1-10之间的整数"
                )

        if "compatibility_mode_enabled" in new_config:
            if not isinstance(new_config["compatibility_mode_enabled"], bool):
                raise HTTPException(status_code=400, detail="兼容性模式开关必须是布尔值")

        if "sensitive_word_replace_enabled" in new_config:
            if not isinstance(new_config["sensitive_word_replace_enabled"], bool):
                raise HTTPException(status_code=400, detail="敏感词替换开关必须是布尔值")

        if "sensitive_word_filter_mode" in new_config:
            if new_config["sensitive_word_filter_mode"] not in ("rewrite", "block"):
                raise HTTPException(status_code=400, detail="过滤模式必须是 rewrite 或 block")
        if "sensitive_word_use_default_keywords" in new_config:
            if not isinstance(new_config["sensitive_word_use_default_keywords"], bool):
                raise HTTPException(status_code=400, detail="内置词库开关必须是布尔值")

        if "sensitive_word_replace_rules" in new_config:
            rules_value = new_config["sensitive_word_replace_rules"]
            if not isinstance(rules_value, str):
                raise HTTPException(status_code=400, detail="敏感词替换规则必须是字符串")
            if len(rules_value) > 20000:
                raise HTTPException(status_code=400, detail="敏感词替换规则过长（最多 20000 字符）")

        for key in ("antigravity_system_prompt_enabled", "antigravity_system_as_user_enabled",
                    "antigravity_system_vowel_obfuscation_enabled",
                    "antigravity_official_tool_alignment_enabled"):
            if key in new_config and not isinstance(new_config[key], bool):
                raise HTTPException(status_code=400, detail="AGY 提示词开关必须是布尔值")

        mode_key = 'antigravity_system_obfuscation_mode'
        legacy_key = 'antigravity_system_vowel_obfuscation_enabled'
        if mode_key in new_config:
            if new_config[mode_key] not in ('off', 'full', 'protected'):
                raise HTTPException(status_code=400, detail="AGY 混淆方案必须是 off、full 或 protected")
            new_config[legacy_key] = new_config[mode_key] != 'off'
        elif legacy_key in new_config:
            new_config[mode_key] = 'protected' if new_config[legacy_key] else 'off'

        if "system_prompt_append" in new_config:
            value = new_config["system_prompt_append"]
            if not isinstance(value, str) or len(value) > 20000:
                raise HTTPException(status_code=400, detail="自定义系统提示必须是字符串，最多 20000 字符")

        if "return_thoughts_to_frontend" in new_config:
            if not isinstance(new_config["return_thoughts_to_frontend"], bool):
                raise HTTPException(status_code=400, detail="思维链返回开关必须是布尔值")

        if "model_thinking_policy" in new_config:
            from src.thinking_policy import THINKING_POLICIES
            if new_config["model_thinking_policy"] not in THINKING_POLICIES:
                raise HTTPException(
                    status_code=400,
                    detail="模型思考策略必须是 auto、lowest 或 off",
                )

        new_config.pop("antigravity_stream2nostream", None)

        if "antigravity_switch_credential_enabled" in new_config:
            if not isinstance(new_config["antigravity_switch_credential_enabled"], bool):
                raise HTTPException(status_code=400, detail="Antigravity切换凭证开关必须是布尔值")

        for hub_key, hub_label in (
            ("antigravity_hub_version", "Antigravity hub 版本号"),
            ("antigravity_hub_cl", "Antigravity hub CL"),
        ):
            if hub_key in new_config:
                hub_value = new_config[hub_key]
                if not isinstance(hub_value, str) or not hub_value.strip():
                    raise HTTPException(status_code=400, detail=f"{hub_label}必须是非空字符串")
                if len(hub_value.strip()) > 64:
                    raise HTTPException(status_code=400, detail=f"{hub_label}过长（最多 64 字符）")
                new_config[hub_key] = hub_value.strip()

        if "antigravity_cli_surface" in new_config:
            surface = new_config["antigravity_cli_surface"]
            if not isinstance(surface, str):
                raise HTTPException(status_code=400, detail="CLI 客户端形态必须是字符串")
            surface = surface.strip().lower()
            if surface not in config.ANTIGRAVITY_CLI_SURFACES:
                raise HTTPException(status_code=400, detail="CLI 客户端形态必须是 tui 或 acp")
            new_config["antigravity_cli_surface"] = surface

        for acp_key, acp_label, acp_limit in (
            ("antigravity_acp_command", "ACP 命令", 512),
            ("antigravity_acp_subcommand", "ACP 子命令", 64),
            ("antigravity_acp_auth_method", "ACP 认证方式", 64),
            ("antigravity_acp_model", "ACP 模型", 128),
            ("antigravity_acp_cwd", "ACP 工作目录", 1024),
            ("antigravity_acp_client_name", "ACP 客户端名称", 64),
            ("antigravity_acp_client_version", "ACP 客户端版本", 64),
            ("antigravity_acp_system_prompt_append", "ACP 追加系统提示", 20000),
        ):
            if acp_key in new_config:
                acp_value = new_config[acp_key]
                if not isinstance(acp_value, str):
                    raise HTTPException(status_code=400, detail=f"{acp_label}必须是字符串")
                if acp_key != "antigravity_acp_system_prompt_append":
                    acp_value = acp_value.strip()
                if len(acp_value) > acp_limit:
                    raise HTTPException(status_code=400, detail=f"{acp_label}过长（最多 {acp_limit} 字符）")
                new_config[acp_key] = acp_value

        if "antigravity_acp_timeout_seconds" in new_config:
            try:
                acp_timeout = float(new_config["antigravity_acp_timeout_seconds"])
                if not math.isfinite(acp_timeout) or acp_timeout <= 0 or acp_timeout > 3600:
                    raise ValueError
            except (TypeError, ValueError, OverflowError):
                raise HTTPException(status_code=400, detail="ACP 超时必须是大于 0 且不超过 3600 的秒数")
            new_config["antigravity_acp_timeout_seconds"] = acp_timeout

        if "antigravity_acp_client_fs_read" in new_config:
            if not isinstance(new_config["antigravity_acp_client_fs_read"], bool):
                raise HTTPException(status_code=400, detail="ACP 文件读取声明必须是布尔值")

        for pacing_flag, flag_label in (
            ("antigravity_pacing_enabled", "Antigravity请求节奏开关"),
            ("antigravity_quota_guard_enabled", "Antigravity额度避让开关"),
        ):
            if pacing_flag in new_config:
                if not isinstance(new_config[pacing_flag], bool):
                    raise HTTPException(status_code=400, detail=f"{flag_label}必须是布尔值")

        for fleet_flag, fleet_label in (
            ("antigravity_fleet_enabled", "全池闸门开关"),
            ("antigravity_dormant_enabled", "账号静默窗口开关"),
        ):
            if fleet_flag in new_config and not isinstance(new_config[fleet_flag], bool):
                raise HTTPException(status_code=400, detail=f"{fleet_label}必须是布尔值")

        for fleet_key, fleet_low, fleet_high, fleet_label in (
            ("antigravity_fleet_inflight", 0, 4096, "全池在飞并发上限"),
            ("antigravity_fleet_rpm", 0, 100000, "全池每分钟请求上限"),
            ("antigravity_dormant_hours", 0, 20, "账号静默小时数"),
        ):
            if fleet_key in new_config:
                try:
                    number = int(new_config[fleet_key])
                    if number < fleet_low or number > fleet_high:
                        raise ValueError
                    new_config[fleet_key] = number
                except (TypeError, ValueError):
                    raise HTTPException(
                        status_code=400,
                        detail=f"{fleet_label}必须是{fleet_low}-{fleet_high}之间的整数",
                    )

        if "antigravity_fleet_wait_seconds" in new_config:
            try:
                wait_seconds = float(new_config["antigravity_fleet_wait_seconds"])
                if wait_seconds < 0 or wait_seconds > 600:
                    raise ValueError
                new_config["antigravity_fleet_wait_seconds"] = wait_seconds
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail="全池闸门等待上限必须是0-600之间的秒数")

        interval_keys = ("antigravity_pacing_min_interval_seconds", "antigravity_pacing_max_interval_seconds")
        if set(interval_keys) & new_config.keys():
            for key in interval_keys:
                if key in new_config:
                    try:
                        value = new_config[key]
                        number = float(value)
                        if isinstance(value, bool) or not math.isfinite(number) or not 0 <= number <= 600:
                            raise ValueError
                        new_config[key] = number
                    except (TypeError, ValueError, OverflowError):
                        raise HTTPException(400, "动态发起间隔必须是0-600之间的有限秒数")
            # Partial API updates must also respect the retained counterpart.
            low = (new_config[interval_keys[0]] if interval_keys[0] in new_config
                   else await config.get_antigravity_pacing_min_interval_seconds())
            high = (new_config[interval_keys[1]] if interval_keys[1] in new_config
                    else await config.get_antigravity_pacing_max_interval_seconds())
            if high > 0 and high < low:
                raise HTTPException(400, "动态发起间隔上限必须不小于下限，填0关闭动态间隔")

        if "antigravity_pacing_base_ms" in new_config:
            try:
                base_ms = int(new_config["antigravity_pacing_base_ms"])
                if base_ms < 0 or base_ms > 600000:
                    raise ValueError
                new_config["antigravity_pacing_base_ms"] = base_ms
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail="请求间隔基准必须是0-600000之间的整数毫秒")

        if "antigravity_pacing_jitter_pct" in new_config:
            try:
                jitter_pct = int(new_config["antigravity_pacing_jitter_pct"])
                if jitter_pct < 0 or jitter_pct > 95:
                    raise ValueError
                new_config["antigravity_pacing_jitter_pct"] = jitter_pct
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail="抖动幅度必须是0-95之间的整数百分比")

        if "antigravity_pacing_concurrency" in new_config:
            try:
                concurrency = int(new_config["antigravity_pacing_concurrency"])
                if concurrency < 1 or concurrency > 64:
                    raise ValueError
                new_config["antigravity_pacing_concurrency"] = concurrency
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail="每账号并发上限必须是1-64之间的整数")

        if "antigravity_pacing_slot_wait_seconds" in new_config:
            try:
                wait_seconds = float(new_config["antigravity_pacing_slot_wait_seconds"])
                if not math.isfinite(wait_seconds) or wait_seconds < 0:
                    raise ValueError
                new_config["antigravity_pacing_slot_wait_seconds"] = wait_seconds
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail="并发排队放行等待必须是大于等于0的有限秒数")

        if "antigravity_quota_guard_threshold" in new_config:
            try:
                threshold = float(new_config["antigravity_quota_guard_threshold"])
                if threshold < 0 or threshold > 0.5:
                    raise ValueError
                new_config["antigravity_quota_guard_threshold"] = threshold
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail="额度避让阈值必须是0-0.5之间的数值")

        if "antigravity_403_recheck_enabled" in new_config:
            if not isinstance(new_config["antigravity_403_recheck_enabled"], bool):
                raise HTTPException(status_code=400, detail="403定期复检开关必须是布尔值")

        if "antigravity_403_recheck_interval" in new_config:
            try:
                interval = int(new_config["antigravity_403_recheck_interval"])
                if interval < 60 or interval > 86400:
                    raise HTTPException(status_code=400, detail="403复检间隔必须在 60-86400 秒之间")
                new_config["antigravity_403_recheck_interval"] = interval
            except (ValueError, TypeError):
                raise HTTPException(status_code=400, detail="403复检间隔必须是有效整数")

        if "antigravity_ttft_fallback_seconds" in new_config:
            try:
                seconds = int(str(new_config["antigravity_ttft_fallback_seconds"]))
                if not 0 <= seconds <= 86400:
                    raise ValueError
            except ValueError as exc:
                raise HTTPException(400, "首次有效响应降级阈值必须是 0–86400 的整数秒") from exc
            new_config["antigravity_ttft_fallback_seconds"] = seconds

        if "antigravity_model_fallback_chain" in new_config:
            chain_value = new_config["antigravity_model_fallback_chain"]
            if not isinstance(chain_value, str):
                raise HTTPException(status_code=400, detail="模型降级链必须是逗号分隔的字符串")
            # 规范化：去空白、去空项、去重；空串表示关闭降级
            chain_items = []
            for item in chain_value.split(","):
                item = item.strip()
                if item and item not in chain_items:
                    chain_items.append(item)
            new_config["antigravity_model_fallback_chain"] = ",".join(chain_items)

        # 验证保活配置
        if "keepalive_url" in new_config:
            if not isinstance(new_config["keepalive_url"], str):
                raise HTTPException(status_code=400, detail="保活URL必须是字符串")

        # 验证调用监控配置
        if "call_records_retention_days" in new_config:
            try:
                days = int(new_config["call_records_retention_days"])
                if days < 1 or days > 365:
                    raise HTTPException(status_code=400, detail="调用记录保留天数必须在 1-365 之间")
                new_config["call_records_retention_days"] = days
            except (ValueError, TypeError):
                raise HTTPException(status_code=400, detail="调用记录保留天数必须是有效整数")

        if "keepalive_interval" in new_config:
            try:
                interval = int(new_config["keepalive_interval"])
                if interval < 5 or interval > 86400:
                    raise HTTPException(status_code=400, detail="保活间隔必须在 5-86400 秒之间")
                new_config["keepalive_interval"] = interval
            except (ValueError, TypeError):
                raise HTTPException(status_code=400, detail="保活间隔必须是有效整数")

        if "dingtalk_webhook_url" in new_config and new_config["dingtalk_webhook_url"] is not None and not isinstance(new_config["dingtalk_webhook_url"], str):
            raise HTTPException(status_code=400, detail="钉钉 Webhook 必须是字符串")
        if "dingtalk_webhook_url" in new_config and new_config["dingtalk_webhook_url"] is not None:
            from src.dingtalk_alert import valid_dingtalk_webhook
            webhook = new_config["dingtalk_webhook_url"].strip()
            if webhook and not valid_dingtalk_webhook(webhook):
                raise HTTPException(status_code=400, detail="Webhook 必须是 HTTPS 钉钉机器人地址")
            new_config["dingtalk_webhook_url"] = webhook
        if "dingtalk_alert_status_codes" in new_config:
            codes = new_config["dingtalk_alert_status_codes"]
            if isinstance(codes, str):
                codes = [x.strip() for x in codes.split(",") if x.strip()]
            if not isinstance(codes, list):
                raise HTTPException(status_code=400, detail="告警返回码必须是逗号分隔的数字")
            try:
                if any(isinstance(x, bool) or not str(x).isdigit() for x in codes):
                    raise ValueError
                codes = sorted({int(x) for x in codes})
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail="告警返回码必须是数字")
            if any(code < 100 or code > 599 for code in codes):
                raise HTTPException(status_code=400, detail="告警返回码必须在 100-599 之间")
            new_config["dingtalk_alert_status_codes"] = codes
        for key, label, minimum, maximum in (
            ("dingtalk_alert_window_minutes", "告警时间窗口", 1, 1440),
            ("dingtalk_alert_threshold", "告警次数阈值", 1, 1000),
            ("dingtalk_alert_cooldown_minutes", "告警冷却时间", 0, 1440),
            ("dingtalk_all_accounts_alert_cooldown_minutes", "账号不可用告警冷却时间", 0, 1440),
        ):
            if key in new_config:
                try:
                    if isinstance(new_config[key], bool) or not str(new_config[key]).isdigit():
                        raise ValueError
                    value = int(new_config[key])
                except (TypeError, ValueError):
                    raise HTTPException(status_code=400, detail=f"{label}必须是整数")
                if value < minimum or value > maximum:
                    raise HTTPException(status_code=400, detail=f"{label}必须在 {minimum}-{maximum} 之间")
                new_config[key] = value
        from src.dingtalk_alert import validate_alert_template, STATUS_TEMPLATE_FIELDS, ACCOUNT_TEMPLATE_FIELDS
        for key, fields in (("dingtalk_alert_template", STATUS_TEMPLATE_FIELDS),
                            ("dingtalk_all_accounts_alert_template", ACCOUNT_TEMPLATE_FIELDS)):
            if key in new_config:
                template = new_config[key]
                if not isinstance(template, str) or len(template) > 5000:
                    raise HTTPException(status_code=400, detail="告警模板必须是 5000 字符以内的字符串")
                try:
                    validate_alert_template(template, fields)
                except ValueError:
                    raise HTTPException(status_code=400, detail="告警模板包含未知变量或无效大括号，请使用页面列出的变量")
        for key in ("dingtalk_all_accounts_alert_enabled", "dingtalk_alert_enabled"):
            if key in new_config and not isinstance(new_config[key], bool):
                raise HTTPException(status_code=400, detail="告警开关必须是布尔值")
        # 验证服务器配置
        if "host" in new_config:
            if not isinstance(new_config["host"], str) or not new_config["host"].strip():
                raise HTTPException(status_code=400, detail="服务器主机地址不能为空")

        if "port" in new_config:
            if (
                not isinstance(new_config["port"], int)
                or new_config["port"] < 1
                or new_config["port"] > 65535
            ):
                raise HTTPException(status_code=400, detail="端口号必须是1-65535之间的整数")

        if "api_password" in new_config:
            if not isinstance(new_config["api_password"], str):
                raise HTTPException(status_code=400, detail="API访问密码必须是字符串")

        if "panel_password" in new_config:
            if not isinstance(new_config["panel_password"], str):
                raise HTTPException(status_code=400, detail="控制面板密码必须是字符串")

        if "password" in new_config:
            if not isinstance(new_config["password"], str):
                raise HTTPException(status_code=400, detail="访问密码必须是字符串")

        # 获取环境变量锁定的配置键
        env_locked_keys = get_env_locked_keys()

        # 直接使用存储适配器保存配置
        storage_adapter = await get_storage_adapter()
        for key, value in new_config.items():
            if key not in env_locked_keys:
                if key == "dingtalk_webhook_url" and value is None:
                    saved = await storage_adapter.delete_config(key)
                else:
                    saved = await storage_adapter.set_config(key, value)
                if not saved:
                    raise HTTPException(status_code=500, detail="配置写入 SQLite 失败，请重试")

        # 重新加载配置缓存（关键！）
        await config.reload_config()

        if set(new_config) & CAPTURE_FIELDS.keys():
            from src.request_capture import maintain_capture
            await maintain_capture()

        # 如果保活相关配置发生变化，立即重启保活服务
        keepalive_keys = {"keepalive_url", "keepalive_interval"}
        if keepalive_keys & set(new_config.keys()):
            try:
                await keepalive_service.restart()
            except Exception as e:
                log.warning(f"重启保活服务失败: {e}")

        # 如果403复检配置发生变化，立即重启复检服务
        recheck_keys = {"antigravity_403_recheck_enabled", "antigravity_403_recheck_interval"}
        if recheck_keys & set(new_config.keys()):
            try:
                from src.antigravity_403_recheck import recheck_service
                await recheck_service.restart()
            except Exception as e:
                log.warning(f"重启403复检服务失败: {e}")

        # 调用记录保留天数变化后，立即按新保留期清理一次
        if "call_records_retention_days" in new_config:
            try:
                from src.call_monitor import get_call_monitor
                await (await get_call_monitor(storage_adapter)).cleanup()
            except Exception as e:
                log.warning(f"按新保留期清理调用记录失败: {e}")

        # 构建响应消息
        response_data = {
            "message": "配置保存成功",
            "saved_config": {k: v for k, v in new_config.items() if k not in env_locked_keys},
        }

        return JSONResponse(content=response_data)

    except HTTPException:
        raise
    except Exception as e:
        log.error(f"保存配置失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


_prompt_fusion_account_lock = asyncio.Lock()


class PromptFusionAccountRequest(BaseModel):
    mode: Literal['inherit', 'on', 'off']


async def _prompt_fusion_account_storage(filename):
    storage = await get_storage_adapter()
    if not await storage.get_credential_state(filename, mode='antigravity'):
        raise HTTPException(404, '账号不存在')
    return storage


@router.get('/prompt-fusion/account/{filename:path}')
async def get_prompt_fusion_account(filename: str, token: str = Depends(verify_panel_token)):
    storage = await _prompt_fusion_account_storage(filename)
    overrides = await storage.get_config('prompt_fusion_accounts', {})
    global_enabled = await storage.get_config('prompt_fusion_enabled', False) is True
    mode = overrides.get(filename, 'inherit')
    return JSONResponse({'mode': mode, 'global_enabled': global_enabled}, headers={'Cache-Control': 'no-store'})


@router.put('/prompt-fusion/account/{filename:path}')
async def save_prompt_fusion_account(filename: str, request: PromptFusionAccountRequest, token: str = Depends(verify_panel_token)):
    async with _prompt_fusion_account_lock:
        storage = await _prompt_fusion_account_storage(filename)
        overrides = dict(await storage.get_config('prompt_fusion_accounts', {}))
        if request.mode == 'inherit':
            overrides.pop(filename, None)
        else:
            overrides[filename] = request.mode
        if not await storage.set_config('prompt_fusion_accounts', overrides):
            raise HTTPException(500, '账号设置保存失败，请重试')
        await config.reload_config()
    return JSONResponse({'mode': request.mode}, headers={'Cache-Control': 'no-store'})
