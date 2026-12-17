import hmac
import os
from typing import Any, List, Mapping, Optional, Tuple

from config import get_antigravity_cli_surface_sync, get_api_password, get_panel_password
from fastapi import Depends, HTTPException, Header, Query, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from log import log

# HTTP Bearer security scheme
security = HTTPBearer()

# ====================== OAuth Configuration ======================

_GEMINICLI_VERSION = "0.35.2"
_GEMINICLI_PLATFORM = "win32"
_GEMINICLI_ARCH = "x64"
_GEMINICLI_SURFACE = "cloud-shell"

def get_geminicli_user_agent(model: str = "") -> str:
    """生成动态 User-Agent: GeminiCLI/{version}/{model} ({platform}; {arch}; {surface})"""
    if model:
        return f"GeminiCLI/{_GEMINICLI_VERSION}/{model} ({_GEMINICLI_PLATFORM}; {_GEMINICLI_ARCH}; {_GEMINICLI_SURFACE})"
    return f"GeminiCLI/{_GEMINICLI_VERSION} ({_GEMINICLI_PLATFORM}; {_GEMINICLI_ARCH}; {_GEMINICLI_SURFACE})"

# 静态常量
GEMINICLI_USER_AGENT = get_geminicli_user_agent()

# Antigravity hub 轨迹指纹默认值（2.35.2 / CL 1029311855，官方二进制实读核验）。
# 请求信封基线见 docs/AGY-2.25.0-HOOK-封控对比-2026-10-21.md。真实客户端 UA：
#   antigravity/hub/<ver> (aidev_client; os_type=<os>; arch=<arch>; cl=<CL>; datacollection_opt_in=<bool>)
# 实际生效值优先级：面板配置 > ENV（ANTIGRAVITY_HUB_VERSION/ANTIGRAVITY_HUB_CL）> 这里的默认值。
# hub 通道周更，CL 只能从新二进制 --stamp 获取；复跑方法见上述文档 §5。
ANTIGRAVITY_HUB_VERSION = os.getenv("ANTIGRAVITY_HUB_VERSION", "2.35.2")
ANTIGRAVITY_HUB_CL = os.getenv("ANTIGRAVITY_HUB_CL", "1029311855")

# 客户端通道：cli（官方命令行客户端）或 hub（IDE 轨道）。
#
# 2026-11-30 起默认 cli：hub（IDE）通道在本机二进制里带有桌面采集能力
# （com.apple.dock / SystemUIServer / DESKTOP_IN_USE / cmd+ctrl+space），
# 声称 IDE 却从不产生桌面遥测，本身就是身份与行为不符；CLI 通道不需要这些，
# 且官方 CLI 实测 CloudCode 走 HTTP/1.1，与网关现有传输一致。
ANTIGRAVITY_CHANNEL = (os.getenv("ANTIGRAVITY_CHANNEL") or "cli").strip().lower()


def antigravity_channel() -> str:
    """当前生效的客户端通道。

    每次调用重读环境变量而不是只用模块常量：测试需要在不重启进程的情况下
    切换通道，运维也能在容器里改 ANTIGRAVITY_CHANNEL 后热生效。
    """
    return (os.getenv("ANTIGRAVITY_CHANNEL") or "cli").strip().lower()


def antigravity_cli_surface() -> str:
    """当前 CLI 通道模拟的客户端形态：``tui``（默认）或 ``acp``。

    1.5.31 实抓显示两种形态的 UA 不同：ACP 在 ``auth_method`` 之后额外带
    ``host_path``（``initialize.clientInfo`` 的 ``name/version``），关闭遥测时
    还会带 ``datacollection_opt_in=false``；TUI 不带这两个字段。系统提示词
    也只有 ACP 的 ``<cli_overrides>`` 多一句 plan/artifact 审批说明，因此按
    同一开关同时选择 UA 与基线，避免出现“UA 是 ACP、system 是 TUI”的混搭。
    取值优先级：面板配置 ``antigravity_cli_surface`` > 环境变量
    ``ANTIGRAVITY_CLI_SURFACE`` > 默认 ``tui``。
    """
    return get_antigravity_cli_surface_sync()

# 官方 CLI 实读值：version 来自 `agy --version`（1.5.32），构建号来自实抓 UA
# 末尾的 cl（1045645575，`antigravity/cli/1.5.32 ... cl=1045645575`）。
# CLI 与 hub 的版本/构建号是两套序列，不能混用。
#
# 变量名刻意避开 ANTIGRAVITY_CLI_VERSION：那是历史「已退役 CLI 轨迹」的部署变量，
# 生产容器里仍是 1.2.7，复用会让 UA 声明一个不存在的组合（version 1.2.7 配
# cl 1045645575）。版本必须与构建号成对核验，不允许随手改。
ANTIGRAVITY_CLI_VERSION = os.getenv("ANTIGRAVITY_AGY_CLI_VERSION", "1.5.32")
ANTIGRAVITY_CLI_BUILD = os.getenv("ANTIGRAVITY_AGY_CLI_BUILD", "1045645575")
ANTIGRAVITY_CLI_AUTH_METHOD = os.getenv("ANTIGRAVITY_AGY_CLI_AUTH_METHOD", "consumer")

# 平台字段的部署级默认值。变量名沿用历史命名（容器里已注入），语义是
# "UA 的 os_type/arch 兜底"。
ANTIGRAVITY_PLATFORM_OS_TYPE = os.getenv("ANTIGRAVITY_CLI_OS_TYPE", "linux")
ANTIGRAVITY_PLATFORM_ARCH = os.getenv("ANTIGRAVITY_CLI_ARCH", "amd64")
# 2.35.x 起官方 hub UA 末尾带遥测开关；实抓为 false（--disable_telemetry）。
DATACOLLECTION_OPT_IN = os.getenv("ANTIGRAVITY_DATACOLLECTION_OPT_IN", "false").strip().lower()


def build_antigravity_user_agent(
    version: Optional[str] = None,
    os_type: str = ANTIGRAVITY_PLATFORM_OS_TYPE,
    arch: str = ANTIGRAVITY_PLATFORM_ARCH,
    cl: Optional[str] = None,
    *,
    surface: Optional[str] = None,
    auth_method: Optional[str] = None,
    business: bool = False,
) -> str:
    """Build the AGY User-Agent for the active channel.

    cli 通道（默认）：
        antigravity/cli/1.5.32 (aidev_client; os_type=linux; arch=amd64;
                                cl=1045645575; auth_method=consumer)
    ACP 形态（ANTIGRAVITY_CLI_SURFACE=acp）在 auth_method 后追加
    ``datacollection_opt_in``（设置 ANTIGRAVITY_CLI_DATACOLLECTION_OPT_IN 时）
    与 ``host_path``（ANTIGRAVITY_CLI_HOST_PATH，默认 unknown/unknown）。
    1.5.32 实抓的业务授权（unified business license）UA 还带
    ``auth_method=gcp; datacollection_opt_in=false; telemetry_force_disabled=true``。
    hub 通道（ANTIGRAVITY_CHANNEL=hub）保持 2.35.x 形态不变。

    version/cl 为 None 时取配置系统值（ENV > 面板配置 > 默认）。
    """
    if antigravity_channel() == "cli":
        method = auth_method or ("gcp" if business else ANTIGRAVITY_CLI_AUTH_METHOD)
        ua = (
            f"antigravity/cli/{version or ANTIGRAVITY_CLI_VERSION} "
            f"(aidev_client; os_type={os_type}; arch={arch}; "
            f"cl={cl or ANTIGRAVITY_CLI_BUILD}; auth_method={method}"
        )
        if (surface or antigravity_cli_surface()) == "acp":
            opt_in = os.getenv("ANTIGRAVITY_CLI_DATACOLLECTION_OPT_IN", "").strip().lower()
            if opt_in in {"true", "false"}:
                ua += f"; datacollection_opt_in={opt_in}"
            host_path = (
                os.getenv("ANTIGRAVITY_CLI_HOST_PATH") or "unknown/unknown"
            ).strip()
            ua += f"; host_path={host_path or 'unknown/unknown'}"
        if business:
            if "datacollection_opt_in=" not in ua:
                ua += "; datacollection_opt_in=false"
            ua += "; telemetry_force_disabled=true"
        return ua + ")"
    if version is None or cl is None:
        from config import get_antigravity_hub_cl_sync, get_antigravity_hub_version_sync

        version = version or get_antigravity_hub_version_sync()
        cl = cl or get_antigravity_hub_cl_sync()
    return (
        f"antigravity/hub/{version} "
        f"(aidev_client; os_type={os_type}; arch={arch}; cl={cl}; "
        f"datacollection_opt_in={DATACOLLECTION_OPT_IN})"
    )


def get_antigravity_user_agent() -> str:
    """构建 Antigravity hub 轨迹 User-Agent。"""
    return build_antigravity_user_agent()


def get_antigravity_user_agent_for(
    credential_data: Optional[Mapping[str, Any]] = None,
    credential_name: Optional[str] = None,
    *,
    version_override: Optional[str] = None,
) -> str:
    """按账号设备画像构建 UA；无账号上下文时退回全局默认。

    同一账号的 UA 必须永久稳定（安装级一致），跨账号必须分散——这是本函数
    存在的唯一理由，不要在调用侧再随机化。

    没有账号上下文（无 credential_data 且无 credential_name）时不引入画像，
    直接沿用全局配置值，保持探测类调用的既有行为。
    """
    if credential_data is None and not credential_name:
        return build_antigravity_user_agent(version_override)

    from src.antigravity_device_profile import cl_for_version, get_device_profile

    profile = get_device_profile(credential_data, credential_name)
    if antigravity_channel() == "cli":
        # CLI 的版本/构建号是独立序列，不能沿用 hub 画像的 hub_version/cl；
        # 只有平台字段（os_type/arch）继续按账号分散。
        business = False
        auth_method = None
        if credential_data:
            from src.antigravity_business import (
                antigravity_account_track,
                ACCOUNT_TRACK_BUSINESS,
            )

            business = antigravity_account_track(credential_data) == ACCOUNT_TRACK_BUSINESS
            raw_method = str(credential_data.get("auth_method") or "").strip().lower()
            if raw_method in {"consumer", "gcp", "enterprise"}:
                auth_method = "gcp" if business else raw_method
        return build_antigravity_user_agent(
            os_type=profile["os_type"], arch=profile["arch"],
            auth_method=auth_method, business=business,
        )

    version = profile["hub_version"]
    cl = profile["cl"]
    if version_override:
        version = version_override
        # 只有实读核验过的版本才带自己的 CL；未核验版本沿用配置值，避免编造。
        cl = cl_for_version(version) or cl
    return build_antigravity_user_agent(
        version=version,
        os_type=profile["os_type"],
        arch=profile["arch"],
        cl=cl,
    )


# 兼容别名：导入期快照；新代码请用 get_antigravity_user_agent()。
ANTIGRAVITY_USER_AGENT = build_antigravity_user_agent()

# 官方 2.31.0 实抓：OAuth token 端点使用 Go 默认 HTTP/2 UA。
# 原生传输会直接省略自定义 UA；此函数保留给少量探测与兼容调用。
def get_antigravity_oauth_user_agent() -> str:
    explicit = os.getenv("ANTIGRAVITY_OAUTH_USER_AGENT", "").strip()
    return explicit or "Go-http-client/2.0"


ANTIGRAVITY_OAUTH_USER_AGENT = os.getenv(
    "ANTIGRAVITY_OAUTH_USER_AGENT", "Go-http-client/2.0"
)

# OAuth Configuration - 标准模式
CLIENT_ID = "681255809395-oo8ft2oprdrnp9e3aqf6av3hmdib135j.apps.googleusercontent.com"
CLIENT_SECRET = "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"
SCOPES = [
    "https://www.googleapis.com/auth/cloud-platform",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/userinfo.profile",
]

# Antigravity OAuth Configuration
ANTIGRAVITY_CLIENT_ID = "1071006060591-tmhssin2h21lcre235vtolojh4g403ep.apps.googleusercontent.com"
ANTIGRAVITY_CLIENT_SECRET = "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"
ANTIGRAVITY_SCOPES = [
    'https://www.googleapis.com/auth/cloud-platform',
    'https://www.googleapis.com/auth/userinfo.email',
    'https://www.googleapis.com/auth/userinfo.profile',
    'https://www.googleapis.com/auth/cclog',
    'https://www.googleapis.com/auth/experimentsandconfigs'
]

# 1.5.32 unified Google 登录（flexible-api）client。官方 CLI 先以
# ``https://www.googleapis.com/auth/flexible-api`` 取得 refresh token，
# 刷新时再按 scope 参数降级到 cloud-platform / aicode 等具体 scope。
ANTIGRAVITY_UNIFIED_CLIENT_ID = (
    "884354919052-36trc1jjb3tguiac32ov6cod268c5blh"
    ".apps.googleusercontent.com"
)
ANTIGRAVITY_UNIFIED_CLIENT_SECRET = (
    "GOCSPX-" + "9YQWpF7RWDC0QTdj-YxKMwR0ZtsX"
)
ANTIGRAVITY_UNIFIED_SCOPES = [
    'https://www.googleapis.com/auth/cloud-platform',
    'https://www.googleapis.com/auth/userinfo.email',
    'https://www.googleapis.com/auth/userinfo.profile',
    'https://www.googleapis.com/auth/cclog',
    'https://www.googleapis.com/auth/experimentsandconfigs',
]
ANTIGRAVITY_AICODE_SCOPE = 'https://www.googleapis.com/auth/aicode'

# 统一的 Token URL（两种模式相同）
TOKEN_URL = "https://oauth2.googleapis.com/token"

# 回调服务器配置
CALLBACK_HOST = "localhost"

# Model name lists for different features
BASE_MODELS = [
    "gemini-2.5-pro",
    "gemini-2.5-flash",
    "gemini-3-flash-preview",
    "gemini-3.1-pro-preview",
    "gemini-3.1-flash-lite",
]


# ====================== Model Helper Functions ======================

def is_fake_streaming_model(model_name: str) -> bool:
    """Check if model name indicates fake streaming should be used."""
    return model_name.startswith("假流式/")


def is_anti_truncation_model(model_name: str) -> bool:
    """Check if model name indicates anti-truncation should be used."""
    # 兼容旧模型列表和客户端配置中的「抗截断/」别名。
    return model_name.startswith(("流式抗截断/", "抗截断/"))


def get_base_model_from_feature_model(model_name: str) -> str:
    """Get base model name from feature model name."""
    # Remove feature prefixes
    for prefix in ["假流式/", "流式抗截断/", "抗截断/"]:
        if model_name.startswith(prefix):
            return model_name[len(prefix) :]
    return model_name


def get_available_models(router_type: str = "openai") -> List[str]:
    """
    Get available models with feature prefixes.

    Args:
        router_type: "openai" or "gemini"

    Returns:
        List of model names with feature prefixes
    """
    models = []

    for base_model in BASE_MODELS:
        # 基础模型
        models.append(base_model)

        # 假流式模型 (前缀格式)
        models.append(f"假流式/{base_model}")

        # 流式抗截断模型 (仅在流式传输时有效，前缀格式)
        models.append(f"流式抗截断/{base_model}")

        # 定义思考后缀（根据模型系列不同）
        thinking_suffixes = []

        # Gemini 2.5 系列: 使用思考预算后缀
        if "gemini-2.5" in base_model:
            thinking_suffixes = ["-max", "-high", "-medium", "-low", "-minimal"]
        # Gemini 3 系列: 使用思考等级后缀
        elif "gemini-3" in base_model:
            if "flash" in base_model:
                # 3-flash-preview: 支持 high/medium/low/minimal
                thinking_suffixes = ["-high", "-medium", "-low", "-minimal"]
            elif "pro" in base_model:
                # 3-pro-preview: 支持 high/low
                thinking_suffixes = ["-high", "-low"]

        search_suffix = "-search"

        # 1. 单独的 thinking 后缀
        for thinking_suffix in thinking_suffixes:
            models.append(f"{base_model}{thinking_suffix}")
            models.append(f"假流式/{base_model}{thinking_suffix}")
            models.append(f"流式抗截断/{base_model}{thinking_suffix}")

        # 2. 单独的 search 后缀
        models.append(f"{base_model}{search_suffix}")
        models.append(f"假流式/{base_model}{search_suffix}")
        models.append(f"流式抗截断/{base_model}{search_suffix}")

        # 3. thinking + search 组合后缀
        for thinking_suffix in thinking_suffixes:
            combined_suffix = f"{thinking_suffix}{search_suffix}"
            models.append(f"{base_model}{combined_suffix}")
            models.append(f"假流式/{base_model}{combined_suffix}")
            models.append(f"流式抗截断/{base_model}{combined_suffix}")

    return models


# ====================== Authentication Functions ======================

def _extract_flexible_token(
    *,
    authorization: Optional[str],
    x_api_key: Optional[str],
    access_token: Optional[str],
    x_goog_api_key: Optional[str],
    x_anthropic_auth_token: Optional[str],
    anthropic_auth_token: Optional[str],
    key: Optional[str],
) -> Tuple[str, str]:
    candidates = (
        (key, "URL parameter 'key'"),
        (x_goog_api_key, "x-goog-api-key header"),
        (x_anthropic_auth_token, "x-anthropic-auth-token header"),
        (anthropic_auth_token, "anthropic-auth-token header"),
        (x_api_key, "x-api-key header"),
        (access_token, "access_token header"),
    )
    for token, method in candidates:
        if token:
            return token, method
    if authorization:
        if not authorization.startswith("Bearer "):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid authentication scheme. Use 'Bearer <token>'",
                headers={"WWW-Authenticate": "Bearer"},
            )
        return authorization[7:], "Authorization Bearer header"
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Missing authentication credentials. Use 'key' URL parameter, 'x-goog-api-key', 'x-anthropic-auth-token', 'anthropic-auth-token', 'x-api-key', 'access_token' header, or 'Authorization: Bearer <token>'",
        headers={"WWW-Authenticate": "Bearer"},
    )

async def authenticate_flexible(
    request: Request,
    authorization: Optional[str] = Header(None),
    x_api_key: Optional[str] = Header(None, alias="x-api-key"),
    access_token: Optional[str] = Header(None, alias="access_token"),
    x_goog_api_key: Optional[str] = Header(None, alias="x-goog-api-key"),
    x_anthropic_auth_token: Optional[str] = Header(None, alias="x-anthropic-auth-token"),
    anthropic_auth_token: Optional[str] = Header(None, alias="anthropic-auth-token"),
    key: Optional[str] = Query(None)
) -> str:
    """
    统一的灵活认证函数，支持多种认证方式

    此函数可以直接用作 FastAPI 的 Depends 依赖

    支持的认证方式:
        - URL 参数: key
        - HTTP 头部: Authorization (Bearer token)
        - HTTP 头部: x-api-key
        - HTTP 头部: access_token
        - HTTP 头部: x-goog-api-key
        - HTTP 头部: x-anthropic-auth-token
        - HTTP 头部: anthropic-auth-token

    Args:
        request: FastAPI Request 对象
        authorization: Authorization 头部值（自动注入）
        x_api_key: x-api-key 头部值（自动注入）
        access_token: access_token 头部值（自动注入）
        x_goog_api_key: x-goog-api-key 头部值（自动注入）
        x_anthropic_auth_token: x-anthropic-auth-token 头部值（自动注入）
        anthropic_auth_token: anthropic-auth-token 头部值（自动注入）
        key: URL 参数 key（自动注入）

    Returns:
        验证通过的token

    Raises:
        HTTPException: 认证失败时抛出异常

    使用示例:
        @router.post("/endpoint")
        async def endpoint(token: str = Depends(authenticate_flexible)):
            # token 已验证通过
            pass
    """
    password = await get_api_password()
    token, auth_method = _extract_flexible_token(
        authorization=authorization,
        x_api_key=x_api_key,
        access_token=access_token,
        x_goog_api_key=x_goog_api_key,
        x_anthropic_auth_token=x_anthropic_auth_token,
        anthropic_auth_token=anthropic_auth_token,
        key=key,
    )
    
    # 验证 token
    if not hmac.compare_digest(token, password):
        log.debug(f"Authentication failed using {auth_method}")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="密码错误"
        )
    
    log.debug(f"Authentication successful using {auth_method}")
    from src.request_capture import capture_context
    if (capture := capture_context.get()) is not None:
        capture.api_key_id = "env"
    return token


async def authenticate_antigravity_key(
    request: Request,
    authorization: Optional[str] = Header(None),
    x_api_key: Optional[str] = Header(None, alias="x-api-key"),
    access_token: Optional[str] = Header(None, alias="access_token"),
    x_goog_api_key: Optional[str] = Header(None, alias="x-goog-api-key"),
    x_anthropic_auth_token: Optional[str] = Header(None, alias="x-anthropic-auth-token"),
    anthropic_auth_token: Optional[str] = Header(None, alias="anthropic-auth-token"),
    key: Optional[str] = Query(None),
):
    """Authenticate Antigravity calls with a managed key or the legacy env key."""
    from src.request_timing import database_timing_scope, mark_stage
    mark_stage("auth_started")
    # Some Gemini clients incorrectly append the API key as
    # ``...:generateContent/key=<token>`` instead of using ``?key=<token>``.
    # Compatibility routes expose that value as ``path_key``.
    path_key = request.path_params.get("path_key")
    if not key and isinstance(path_key, str) and path_key:
        key = path_key

    token, auth_method = _extract_flexible_token(
        authorization=authorization,
        x_api_key=x_api_key,
        access_token=access_token,
        x_goog_api_key=x_goog_api_key,
        x_anthropic_auth_token=x_anthropic_auth_token,
        anthropic_auth_token=anthropic_auth_token,
        key=key,
    )
    password = await get_api_password()
    if hmac.compare_digest(token, password):
        from src.api_keys import ApiKeyPrincipal

        log.debug(f"Antigravity authentication successful using {auth_method} (environment key)")
        from src.request_capture import capture_context
        if (capture := capture_context.get()) is not None:
            capture.api_key_id = "env"
        mark_stage("auth_finished")
        return ApiKeyPrincipal("env", "环境配置密钥", "environment", "env")
    try:
        from src.api_keys import ApiKeyAuthError, ApiKeyService
        from src.storage_adapter import get_storage_adapter

        storage = await get_storage_adapter()
        with database_timing_scope("auth"):
            principal = await ApiKeyService(storage).authenticate(token)
        from src.request_capture import capture_context
        if (capture := capture_context.get()) is not None:
            capture.api_key_id = principal.api_key_id
        mark_stage("auth_finished")
        return principal
    except ApiKeyAuthError as exc:
        if exc.status_code == 429 and exc.api_key_id:
            from src.call_monitor import record_gateway_rejection
            from src.rate_limits import RateLimit

            await record_gateway_rejection(RateLimit("gateway", exc.reason),
                                          api_key_id=exc.api_key_id, storage=storage)
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    except HTTPException:
        raise
    except Exception as exc:
        log.error(f"Managed API key authentication unavailable: {type(exc).__name__}")
        raise HTTPException(status_code=503, detail="密钥认证服务暂不可用") from exc


# 为了保持向后兼容，保留旧函数名作为别名
authenticate_bearer = authenticate_flexible
authenticate_gemini_flexible = authenticate_flexible


# ====================== Panel Authentication Functions ======================

async def verify_panel_token(credentials: HTTPAuthorizationCredentials = Depends(security)) -> str:
    """
    简化的控制面板密码验证函数

    直接验证Bearer token是否等于控制面板密码

    Args:
        credentials: HTTPAuthorizationCredentials 自动注入

    Returns:
        验证通过的token

    Raises:
        HTTPException: 密码错误时抛出401异常
    """

    password = await get_panel_password()
    if credentials.credentials != password:
        raise HTTPException(status_code=401, detail="密码错误")
    return credentials.credentials
