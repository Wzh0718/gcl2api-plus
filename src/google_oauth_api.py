"""
Google OAuth2 认证模块
"""

import time
import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlencode

import jwt

from config import (
    antigravity_host_candidates,
    get_googleapis_proxy_url,
    get_oauth_proxy_url,
    get_resource_manager_api_url,
    get_service_usage_api_url,
)
from log import log

from src.httpx_client import get_async, post_async
from src.oauth_clients import get_candidates, list_clients
from src.oauth_error_evidence import record_refresh_failure
from src.operational_audit import emit as audit, reference
from src.auth_timing import auth_stage
import uuid

ENVIRONMENT_WARMUP_TIMEOUT = 5.0


class ProjectEligibilityError(ValueError):
    """Google 未分配项目时返回的账号资格限制。"""

    def __init__(self, reason_codes):
        self.reason_codes = reason_codes
        reasons = ", ".join(reason_codes)
        if "RESTRICTED_AGE" in reason_codes:
            message = (
                f"无法获取真实 project_id：Google 返回年龄限制（{reasons}）。"
                "请检查账号真实生日及年龄验证状态；如已满 18 岁，请完成年龄验证后重新登录："
                "https://myaccount.google.com/age-verification"
            )
        elif "VALIDATION_REQUIRED" in reason_codes:
            message = f"无法获取真实 project_id：Google 要求验证账号（{reasons}），请在官方 Antigravity 客户端完成验证后重新登录"
        else:
            message = f"无法获取真实 project_id：Google 返回账号资格限制（{reasons}），请检查账号是否符合使用要求"
        super().__init__(message)


def _check_project_eligibility(data: Dict[str, Any]) -> None:
    """只在缺少项目时报告限制，避免将某个不可用档位误判为账号不可用。"""
    if data.get("cloudaicompanionProject"):
        return
    reasons = list(dict.fromkeys(
        tier["reasonCode"] for tier in (data.get("ineligibleTiers") or [])
        if isinstance(tier, dict) and isinstance(tier.get("reasonCode"), str) and tier["reasonCode"]
    ))
    if reasons:
        raise ProjectEligibilityError(reasons)


class TokenError(Exception):
    """Token相关错误"""

    def __init__(self, message, *, status_code=None, error_code=None, evidence_id=None):
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code
        self.evidence_id = evidence_id


@auth_stage
async def refresh_access_token_with_clients(
    refresh_token: str,
    proxy_url: Any = ...,
    preferred_client_key: Optional[str] = None,
    scopes: Optional[List[str]] = None,
) -> Tuple[Dict[str, Any], Optional[str]]:
    """Refresh through one stable OAuth client and the official Go transport profile."""
    oauth_base_url = await get_oauth_proxy_url()
    token_url = f"{oauth_base_url.rstrip('/')}/token"
    client = get_candidates(preferred_client_key)[0]
    data = {
        "client_id": client.client_id,
        "client_secret": client.client_secret,
        "refresh_token": refresh_token,
        "grant_type": "refresh_token",
    }
    # 1.5.32 unified token 只有 flexible-api scope；官方 CLI 在刷新时用
    # ``scope=...`` 降级到 cloud-platform / aicode 等实际调用所需 scope。
    # 旧版个人 OAuth token 不传 scope，保持原有刷新行为。
    if scopes:
        data["scope"] = " ".join(scopes)
    from config import get_antigravity_native_transport_enabled_sync

    evidence_context = dict(
        refresh_token=refresh_token, client_key=client.key,
        client_secret=client.client_secret, proxy_url=proxy_url, token_url=token_url,
        transport="antigravity_native" if get_antigravity_native_transport_enabled_sync() else "httpx",
        started=time.monotonic(),
    )
    network_event_id = uuid.uuid4().hex
    audit("oauth_http_started", network_event_id=network_event_id, oauth_client_key=client.key,
          endpoint_ref=reference(token_url), proxy_config_ref=reference(proxy_url) if isinstance(proxy_url, str) else None)
    try:
        response = await post_async(
            token_url,
            data=data,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            proxy_url=proxy_url,
            transport="antigravity",
        )
    except BaseException as e:
        audit("oauth_http_finished", network_event_id=network_event_id, outcome="exception",
              error_type=type(e).__name__, duration_ms=round((time.monotonic()-evidence_context["started"])*1000))
        if not isinstance(e, Exception):
            raise
        event_id = record_refresh_failure(exception=e, **evidence_context)
        error_msg = f"刷新请求异常 (client={client.key}, oauth_event_id={event_id}): {type(e).__name__}"
        log.error(error_msg)
        raise TokenError(error_msg, evidence_id=event_id) from e

    audit("oauth_http_finished", network_event_id=network_event_id, http_status=response.status_code,
          duration_ms=round((time.monotonic()-evidence_context["started"])*1000), outcome="response")
    if response.status_code == 200:
        log.debug(f"Token刷新成功 (client={client.key})")
        return response.json(), client.key
    from src.antigravity_400_classifier import classify_antigravity_400

    event_id = record_refresh_failure(response=response, **evidence_context)
    decision = classify_antigravity_400(response.text or "", source="oauth")
    raise TokenError(
        f"OAuth client 刷新失败 (client={client.key}, oauth_event_id={event_id}): "
        f"HTTP {response.status_code}: {decision.to_json()}",
        status_code=response.status_code,
        error_code=decision.reason.lower(),
        evidence_id=event_id,
    )


def _credential_scopes_from_dict(data: Dict[str, Any]) -> List[str]:
    """恢复 unified 凭证的刷新 scope 集合。

    旧版凭证没有 scope 字段，返回空列表，刷新请求不带 ``scope``。
    """
    explicit = data.get("token_scopes") or data.get("scopes")
    if isinstance(explicit, (list, tuple)):
        scopes = [str(item).strip() for item in explicit if str(item).strip()]
        if scopes:
            return scopes
    if data.get("unified"):
        from src.antigravity_business import (
            ACCOUNT_TRACK_BUSINESS,
            antigravity_account_track,
            unified_scope_list,
        )

        return unified_scope_list(
            business=antigravity_account_track(data) == ACCOUNT_TRACK_BUSINESS
        )
    return []


class Credentials:
    """凭证类"""

    def __init__(
        self,
        access_token: str,
        refresh_token: str = None,
        client_id: str = None,
        client_secret: str = None,
        expires_at: datetime = None,
        project_id: str = None,
        proxy_url: Any = ...,
        oauth_client_key: str = None,
        scopes: Optional[List[str]] = None,
    ):
        self.access_token = access_token
        self.refresh_token = refresh_token
        self.client_id = client_id
        self.client_secret = client_secret
        self.expires_at = expires_at
        self.project_id = project_id
        self.proxy_url = proxy_url
        self.oauth_client_key = oauth_client_key
        self.scopes = list(scopes or [])
        self._refresh_callback = None

        # 反代配置将在使用时异步获取
        self.oauth_base_url = None
        self.token_endpoint = None

    def is_expired(self) -> bool:
        """检查token是否过期"""
        if not self.expires_at:
            return True

        # 提前3分钟认为过期
        buffer = timedelta(minutes=3)
        return (self.expires_at - buffer) <= datetime.now(timezone.utc)

    async def refresh_if_needed(self) -> bool:
        """如果需要则刷新token"""
        if self._refresh_callback is not None:
            return await self._refresh_callback()
        if not self.is_expired():
            return False

        if not self.refresh_token:
            raise TokenError("需要刷新令牌但未提供")

        await self.refresh()
        return True

    def _is_antigravity_credential(self) -> bool:
        """判断是否为 antigravity 凭证（走多 client 降级刷新）"""
        if self.oauth_client_key:
            return True
        if self.client_id:
            return any(c.client_id == self.client_id for c in list_clients())
        return False

    def _antigravity_preferred_client_key(self) -> Optional[str]:
        """多 client 刷新的首选 key：优先已记录的 oauth_client_key，其次按 client_id 反查"""
        if self.oauth_client_key:
            return self.oauth_client_key
        for client in list_clients():
            if client.client_id == self.client_id:
                return client.key
        return None

    async def _refresh_antigravity(self):
        """antigravity 凭证的多 client 降级刷新"""
        token_data, client_key = await refresh_access_token_with_clients(
            self.refresh_token,
            proxy_url=self.proxy_url,
            preferred_client_key=self._antigravity_preferred_client_key(),
            scopes=self.scopes or None,
        )
        self.access_token = token_data["access_token"]

        if "expires_in" in token_data:
            expires_in = int(token_data["expires_in"])
            current_utc = datetime.now(timezone.utc)
            self.expires_at = current_utc + timedelta(seconds=expires_in)
            log.debug(
                f"Token刷新: 当前UTC时间={current_utc.isoformat()}, "
                f"有效期={expires_in}秒, "
                f"过期时间={self.expires_at.isoformat()}"
            )

        # Google 通常不返回新 refresh_token，未返回时保留原 RT
        if "refresh_token" in token_data:
            self.refresh_token = token_data["refresh_token"]

        # 记录成功使用的 client，后续刷新优先使用
        self.oauth_client_key = client_key
        log.debug(f"Token刷新成功 (client={client_key})，过期时间: {self.expires_at}")

    async def refresh(self):
        """刷新访问令牌"""
        if self._refresh_callback is not None:
            await self._refresh_callback()
            return
        if not self.refresh_token:
            raise TokenError("无刷新令牌")

        # antigravity 凭证走多 client 降级刷新
        if self._is_antigravity_credential():
            await self._refresh_antigravity()
            return

        data = {
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "refresh_token": self.refresh_token,
            "grant_type": "refresh_token",
        }

        try:
            oauth_base_url = await get_oauth_proxy_url()
            token_url = f"{oauth_base_url.rstrip('/')}/token"
            response = await post_async(
                token_url,
                data=data,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                proxy_url=self.proxy_url,
            )
            response.raise_for_status()

            token_data = response.json()
            self.access_token = token_data["access_token"]

            if "expires_in" in token_data:
                expires_in = int(token_data["expires_in"])
                current_utc = datetime.now(timezone.utc)
                self.expires_at = current_utc + timedelta(seconds=expires_in)
                log.debug(
                    f"Token刷新: 当前UTC时间={current_utc.isoformat()}, "
                    f"有效期={expires_in}秒, "
                    f"过期时间={self.expires_at.isoformat()}"
                )

            if "refresh_token" in token_data:
                self.refresh_token = token_data["refresh_token"]

            log.debug(f"Token刷新成功，过期时间: {self.expires_at}")

        except Exception as e:
            error_msg = str(e)
            status_code = None
            if hasattr(e, 'response') and hasattr(e.response, 'status_code'):
                status_code = e.response.status_code
                error_msg = f"Token刷新失败 (HTTP {status_code}): {error_msg}"
            else:
                error_msg = f"Token刷新失败: {error_msg}"

            log.error(error_msg)
            token_error = TokenError(error_msg)
            token_error.status_code = status_code
            raise token_error

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Credentials":
        """从字典创建凭证"""
        # 处理过期时间
        expires_at = None
        if "expiry" in data and data["expiry"]:
            try:
                expiry_str = data["expiry"]
                if isinstance(expiry_str, str):
                    if expiry_str.endswith("Z"):
                        expires_at = datetime.fromisoformat(expiry_str.replace("Z", "+00:00"))
                    elif "+" in expiry_str:
                        expires_at = datetime.fromisoformat(expiry_str)
                    else:
                        expires_at = datetime.fromisoformat(expiry_str).replace(tzinfo=timezone.utc)
            except ValueError:
                log.warning(f"无法解析过期时间: {expiry_str}")

        return cls(
            access_token=data.get("token") or data.get("access_token", ""),
            refresh_token=data.get("refresh_token"),
            client_id=data.get("client_id"),
            client_secret=data.get("client_secret"),
            expires_at=expires_at,
            project_id=data.get("project_id"),
            proxy_url=data.get("proxy_url", ...),
            oauth_client_key=data.get("oauth_client_key"),
            scopes=_credential_scopes_from_dict(data),
        )

    def to_dict(self) -> Dict[str, Any]:
        """转为字典"""
        result = {
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "project_id": self.project_id,
        }

        if self.expires_at:
            result["expiry"] = self.expires_at.isoformat()

        if self.oauth_client_key:
            result["oauth_client_key"] = self.oauth_client_key

        return result


class Flow:
    """OAuth流程类"""

    def __init__(
        self, client_id: str, client_secret: str, scopes: List[str], redirect_uri: str = None
    ):
        self.client_id = client_id
        self.client_secret = client_secret
        self.scopes = scopes
        self.redirect_uri = redirect_uri

        # 反代配置将在使用时异步获取
        self.oauth_base_url = None
        self.token_endpoint = None
        self.auth_endpoint = "https://accounts.google.com/o/oauth2/auth"

        self.credentials: Optional[Credentials] = None

    def get_auth_url(self, state: str = None, **kwargs) -> str:
        """生成授权URL"""
        params = {
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
            "scope": " ".join(self.scopes),
            "response_type": "code",
            "access_type": "offline",
            "prompt": "consent",
            "include_granted_scopes": "true",
        }

        if state:
            params["state"] = state

        params.update(kwargs)
        return f"{self.auth_endpoint}?{urlencode(params)}"

    @auth_stage
    async def exchange_code(self, code: str) -> Credentials:
        """用授权码换取token"""
        data = {
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "redirect_uri": self.redirect_uri,
            "code": code,
            "grant_type": "authorization_code",
        }

        try:
            oauth_base_url = await get_oauth_proxy_url()
            token_url = f"{oauth_base_url.rstrip('/')}/token"
            response = await asyncio.wait_for(
                post_async(token_url, data=data,
                           headers={"Content-Type": "application/x-www-form-urlencoded"},
                           timeout=30.0),
                timeout=30.0,
            )
            response.raise_for_status()

            token_data = response.json()

            # 计算过期时间
            expires_at = None
            if "expires_in" in token_data:
                expires_in = int(token_data["expires_in"])
                expires_at = datetime.now(timezone.utc) + timedelta(seconds=expires_in)

            # 创建凭证对象
            self.credentials = Credentials(
                access_token=token_data["access_token"],
                refresh_token=token_data.get("refresh_token"),
                client_id=self.client_id,
                client_secret=self.client_secret,
                expires_at=expires_at,
            )

            return self.credentials

        except asyncio.TimeoutError as e:
            raise TokenError("授权换取令牌超时（30 秒），请重新授权后重试") from e
        except Exception as e:
            error_msg = f"获取token失败: {str(e)}"
            log.error(error_msg)
            raise TokenError(error_msg)


class ServiceAccount:
    """Service Account类"""

    def __init__(
        self, email: str, private_key: str, project_id: str = None, scopes: List[str] = None
    ):
        self.email = email
        self.private_key = private_key
        self.project_id = project_id
        self.scopes = scopes or []

        # 反代配置将在使用时异步获取
        self.oauth_base_url = None
        self.token_endpoint = None

        self.access_token: Optional[str] = None
        self.expires_at: Optional[datetime] = None

    def is_expired(self) -> bool:
        """检查token是否过期"""
        if not self.expires_at:
            return True

        buffer = timedelta(minutes=3)
        return (self.expires_at - buffer) <= datetime.now(timezone.utc)

    def create_jwt(self) -> str:
        """创建JWT令牌"""
        now = int(time.time())

        payload = {
            "iss": self.email,
            "scope": " ".join(self.scopes) if self.scopes else "",
            "aud": self.token_endpoint,
            "exp": now + 3600,
            "iat": now,
        }

        return jwt.encode(payload, self.private_key, algorithm="RS256")

    async def get_access_token(self) -> str:
        """获取访问令牌"""
        if not self.is_expired() and self.access_token:
            return self.access_token

        assertion = self.create_jwt()

        data = {"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion}

        try:
            oauth_base_url = await get_oauth_proxy_url()
            token_url = f"{oauth_base_url.rstrip('/')}/token"
            response = await post_async(
                token_url, data=data, headers={"Content-Type": "application/x-www-form-urlencoded"}
            )
            response.raise_for_status()

            token_data = response.json()
            self.access_token = token_data["access_token"]

            if "expires_in" in token_data:
                expires_in = int(token_data["expires_in"])
                self.expires_at = datetime.now(timezone.utc) + timedelta(seconds=expires_in)

            return self.access_token

        except Exception as e:
            error_msg = f"Service Account获取token失败: {str(e)}"
            log.error(error_msg)
            raise TokenError(error_msg)

    @classmethod
    def from_dict(cls, data: Dict[str, Any], scopes: List[str] = None) -> "ServiceAccount":
        """从字典创建Service Account凭证"""
        return cls(
            email=data["client_email"],
            private_key=data["private_key"],
            project_id=data.get("project_id"),
            scopes=scopes,
        )


# 工具函数
@auth_stage
async def get_user_info(
    credentials: Credentials, *, antigravity: bool = False
) -> Optional[Dict[str, Any]]:
    """获取用户信息"""
    await credentials.refresh_if_needed()

    try:
        googleapis_base_url = await get_googleapis_proxy_url()
        userinfo_url = f"{googleapis_base_url.rstrip('/')}/oauth2/v2/userinfo"
        response = await get_async(
            userinfo_url,
            headers={"Authorization": f"Bearer {credentials.access_token}"},
            proxy_url=credentials.proxy_url,
            transport="antigravity" if antigravity else None,
        )
        response.raise_for_status()
        return response.json()
    except Exception as e:
        log.error(f"获取用户信息失败: {type(e).__name__}")
        return None


async def get_user_email(
    credentials: Credentials, *, antigravity: bool = False
) -> Optional[str]:
    """获取用户邮箱地址"""
    try:
        # 确保凭证有效
        await credentials.refresh_if_needed()

        # 调用Google userinfo API获取邮箱
        user_info = await get_user_info(credentials, antigravity=antigravity)
        if user_info:
            email = user_info.get("email")
            if email:
                log.info(f"成功获取邮箱地址: {email}")
                return email
            else:
                log.warning(f"userinfo响应中没有邮箱信息: {user_info}")
                return None
        else:
            log.warning("获取用户信息失败")
            return None

    except Exception as e:
        log.error(f"获取用户邮箱失败: {e}")
        return None


async def fetch_user_email_from_file(cred_data: Dict[str, Any]) -> Optional[str]:
    """从凭证数据获取用户邮箱地址（支持统一存储）"""
    try:
        # 直接从凭证数据创建凭证对象
        credentials = Credentials.from_dict(cred_data)
        if not credentials or not credentials.access_token:
            log.warning("无法从凭证数据创建凭证对象或获取访问令牌")
            return None

        # 获取邮箱
        return await get_user_email(credentials)

    except Exception as e:
        log.error(f"从凭证数据获取用户邮箱失败: {e}")
        return None


async def validate_token(token: str) -> Optional[Dict[str, Any]]:
    """验证访问令牌"""
    try:
        oauth_base_url = await get_oauth_proxy_url()
        tokeninfo_url = f"{oauth_base_url.rstrip('/')}/tokeninfo?access_token={token}"

        response = await get_async(tokeninfo_url)
        response.raise_for_status()
        return response.json()
    except Exception as e:
        log.error(f"验证令牌失败: {e}")
        return None


async def enable_required_apis(credentials: Credentials, project_id: str) -> bool:
    """自动启用必需的API服务"""
    try:
        # 确保凭证有效
        if credentials.is_expired() and credentials.refresh_token:
            await credentials.refresh()

        headers = {
            "Authorization": f"Bearer {credentials.access_token}",
            "Content-Type": "application/json",
            "User-Agent": "geminicli-oauth/1.0",
        }

        # 需要启用的服务列表
        required_services = [
            "geminicloudassist.googleapis.com",  # Gemini Cloud Assist API
            "cloudaicompanion.googleapis.com",  # Gemini for Google Cloud API
        ]

        for service in required_services:
            log.info(f"正在检查并启用服务: {service}")

            # 检查服务是否已启用
            service_usage_base_url = await get_service_usage_api_url()
            check_url = (
                f"{service_usage_base_url.rstrip('/')}/v1/projects/{project_id}/services/{service}"
            )
            try:
                check_response = await get_async(check_url, headers=headers, proxy_url=credentials.proxy_url)
                if check_response.status_code == 200:
                    service_data = check_response.json()
                    if service_data.get("state") == "ENABLED":
                        log.info(f"服务 {service} 已启用")
                        continue
            except Exception as e:
                log.debug(f"检查服务状态失败，将尝试启用: {e}")

            # 启用服务
            enable_url = f"{service_usage_base_url.rstrip('/')}/v1/projects/{project_id}/services/{service}:enable"
            try:
                enable_response = await post_async(enable_url, headers=headers, json={}, proxy_url=credentials.proxy_url)

                if enable_response.status_code in [200, 201]:
                    log.info(f"✅ 成功启用服务: {service}")
                elif enable_response.status_code == 400:
                    error_data = enable_response.json()
                    if "already enabled" in error_data.get("error", {}).get("message", "").lower():
                        log.info(f"✅ 服务 {service} 已经启用")
                    else:
                        log.warning(f"⚠️ 启用服务 {service} 时出现警告: {error_data}")
                else:
                    log.warning(
                        f"⚠️ 启用服务 {service} 失败: {enable_response.status_code} - {enable_response.text}"
                    )

            except Exception as e:
                log.warning(f"⚠️ 启用服务 {service} 时发生异常: {e}")

        return True

    except Exception as e:
        log.error(f"启用API服务时发生错误: {e}")
        return False


async def get_user_projects(credentials: Credentials) -> List[Dict[str, Any]]:
    """获取用户可访问的Google Cloud项目列表"""
    try:
        # 确保凭证有效
        if credentials.is_expired() and credentials.refresh_token:
            await credentials.refresh()

        headers = {
            "Authorization": f"Bearer {credentials.access_token}",
            "User-Agent": "geminicli-oauth/1.0",
        }

        # 使用Resource Manager API的正确域名和端点
        resource_manager_base_url = await get_resource_manager_api_url()
        url = f"{resource_manager_base_url.rstrip('/')}/v1/projects"
        log.info(f"正在调用API: {url}")
        response = await get_async(url, headers=headers, proxy_url=credentials.proxy_url)

        log.info(f"API响应状态码: {response.status_code}")
        if response.status_code != 200:
            log.error(f"API 请求失败: HTTP {response.status_code}")

        if response.status_code == 200:
            data = response.json()
            projects = data.get("projects", [])
            # 只返回活跃的项目
            active_projects = [
                project for project in projects if project.get("lifecycleState") == "ACTIVE"
            ]
            log.info(f"获取到 {len(active_projects)} 个活跃项目")
            return active_projects
        else:
            log.warning(f"获取项目列表失败: HTTP {response.status_code}")
            return []

    except Exception as e:
        log.error(f"获取用户项目列表失败: {e}")
        return []


async def select_default_project(projects: List[Dict[str, Any]]) -> Optional[str]:
    """从项目列表中选择默认项目"""
    if not projects:
        return None

    # 策略1：查找显示名称或项目ID包含"default"的项目
    for project in projects:
        display_name = project.get("displayName", "").lower()
        # Google API returns projectId in camelCase
        project_id = project.get("projectId", "")
        if "default" in display_name or "default" in project_id.lower():
            log.info(f"选择默认项目: {project_id} ({project.get('displayName', project_id)})")
            return project_id

    # 策略2：选择第一个项目
    first_project = projects[0]
    # Google API returns projectId in camelCase
    project_id = first_project.get("projectId", "")
    log.info(
        f"选择第一个项目作为默认: {project_id} ({first_project.get('displayName', project_id)})"
    )
    return project_id


@auth_stage
async def fetch_project_id_and_tier(
    access_token: str,
    user_agent: str,
    api_base_url: str,
    include_credits: bool = False,
    proxy_url: Any = ...,
) -> Tuple[Optional[str], Optional[str]] | Tuple[Optional[str], Optional[str], Optional[int]]:
    """
    从 API 获取 project_id 和订阅等级

    Args:
        access_token: Google OAuth access token
        user_agent: User-Agent header
        api_base_url: API base URL (e.g., antigravity or code assist endpoint)

    Returns:
        默认返回 (project_id, subscription_tier)
        当 include_credits=True 时返回 (project_id, subscription_tier, credit_amount)
        subscription_tier 可能是 "FREE", "PRO", "ULTRA" 或 None
        credit_amount 为积分数量（整数）或 None
    """
    headers = {
        'User-Agent': user_agent,
        'Authorization': f'Bearer {access_token}',
        'Content-Type': 'application/json',
        'Accept-Encoding': 'gzip'
    }

    subscription_tier = None
    credit_amount: Optional[int] = None

    # 步骤 1: 尝试 loadCodeAssist（tier 在 _try_load_code_assist 内完成映射）
    try:
        project_id, subscription_tier, raw_credit_amount = await _try_load_code_assist(api_base_url, headers, proxy_url=proxy_url)

        if raw_credit_amount is not None:
            try:
                credit_amount = int(raw_credit_amount)
                log.info(
                    f"[fetch_project_id_and_tier] Found credit_amount: {credit_amount}"
                )
            except (TypeError, ValueError):
                log.warning(
                    f"[fetch_project_id_and_tier] Invalid credit_amount: {raw_credit_amount}"
                )

        if subscription_tier:
            log.info(
                f"[fetch_project_id_and_tier] loadCodeAssist tier: '{subscription_tier}'"
            )

        if project_id:
            await warm_antigravity_environment(api_base_url, headers, project_id, proxy_url=proxy_url)
            if include_credits:
                return project_id, subscription_tier, credit_amount
            return project_id, subscription_tier

        log.warning("[fetch_project_id_and_tier] loadCodeAssist did not return project_id, falling back to onboardUser")

    except ProjectEligibilityError:
        raise
    except Exception as e:
        log.warning(f"[fetch_project_id_and_tier] loadCodeAssist failed: {type(e).__name__}: {e}")
        log.warning("[fetch_project_id_and_tier] Falling back to onboardUser")

    # 步骤 2: 回退到 onboardUser
    try:
        project_id = await _try_onboard_user(api_base_url, headers, proxy_url=proxy_url)
        if project_id:
            await warm_antigravity_environment(api_base_url, headers, project_id, proxy_url=proxy_url)
            if include_credits:
                return project_id, subscription_tier, credit_amount
            return project_id, subscription_tier

        log.error("[fetch_project_id_and_tier] Failed to get project_id from both loadCodeAssist and onboardUser")
        if include_credits:
            return None, subscription_tier, credit_amount
        return None, subscription_tier

    except ProjectEligibilityError:
        raise
    except Exception as e:
        log.error(f"[fetch_project_id_and_tier] onboardUser failed: {type(e).__name__}: {e}")
        import traceback
        log.debug(f"[fetch_project_id_and_tier] Traceback: {traceback.format_exc()}")
        if include_credits:
            return None, subscription_tier, credit_amount
        return None, subscription_tier


@auth_stage
async def warm_antigravity_environment(
    api_base_url: str,
    headers: dict,
    project_id: Optional[str],
    *,
    proxy_url: Any = ...,
    credential_data: Optional[Dict[str, Any]] = None,
) -> None:
    """按官方客户端环境形状补发 fetchUserInfo / listExperiments。

    官方客户端（antigravity-re/run/capture.log）在账号激活后会调用这两个
    环境端点；此处仅在登录/检验等低频路径补发，不进热路径。
    任何失败只记 debug，不影响主流程。
    """
    if not project_id:
        return
    if credential_data:
        from src.antigravity_business import is_antigravity_business_credential

        if is_antigravity_business_credential(credential_data):
            # 1.5.32 业务账号的 startup 请求走 BAIC fetchConfig，
            # 不再向 consumer 端点发送 fetchUserInfo / listExperiments。
            return
    async def send(path, body):
        try:
            await post_async(
                f"{api_base_url.rstrip('/')}{path}",
                json=body,
                headers=headers,
                timeout=ENVIRONMENT_WARMUP_TIMEOUT,
                proxy_url=proxy_url, transport="antigravity",
            )
        except Exception as e:
            log.debug(
                f"[warm_antigravity_environment] {path} 补环境调用失败（忽略）: "
                f"{type(e).__name__}: {e}"
            )

    # Independent optional requests share one wall-clock budget. Await/cancel
    # both here so no account work survives the caller's cancellation.
    try:
        await asyncio.wait_for(asyncio.gather(
            send("/v1internal:fetchUserInfo", {"project": project_id}),
            send("/v1internal:listExperiments", {
                "project": project_id, "metadata": {"updateChannel": "stable"}
            }),
        ), timeout=ENVIRONMENT_WARMUP_TIMEOUT)
    except asyncio.TimeoutError:
        log.info("[AUTH_TIMING] environment enrichment exceeded 5s; continuing")


def _map_tier(
    tier_name: Optional[str],
    tier_id: Optional[str],
    is_paid: bool,
) -> Optional[str]:
    """
    将 loadCodeAssist 返回的 tier name/id 映射为统一 tier（ultra/plus/pro/free）。

    规则（对齐 Antigravity-Manager 的做法，避免 Google 更换 tier id 导致误判）：
    1. name/id 中含 "ultra" -> ultra（最优先，避免 "Google AI Ultra" 被 id 表漏判）
    2. name/id 中含 "plus" -> plus（Google AI Plus；paidTier id=g1-plus-tier，
       名字仍是 "Antigravity Starter Quota"，必须在 free 判定之前命中）
    3. 已知 pro id 或含 "pro" -> pro
    4. standard-tier：付费档按 pro，免费档按 free
    5. 含 "free" -> free
    6. 无法识别：付费档按 pro（确实是付费订阅），免费档返回 None（不谎报）
    """
    candidates = [c.lower() for c in (tier_name, tier_id) if c]
    for t in candidates:
        if "ultra" in t:
            return "ultra"
    for t in candidates:
        if "plus" in t:
            return "plus"
    for t in candidates:
        if t in ("g1-pro-tier", "helium-tier") or "pro" in t:
            return "pro"
        if t == "standard-tier":
            return "pro" if is_paid else "free"
        if "free" in t:
            return "free"
    return "pro" if is_paid else None


async def _try_load_code_assist(
    api_base_url: str,
    headers: dict,
    proxy_url: Any = ...,
) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """
    尝试通过 loadCodeAssist 获取 project_id 和订阅等级

    Returns:
        (project_id, subscription_tier, credit_amount) 元组
        subscription_tier 可能是 "FREE", "PRO", "ULTRA" 或 None
        credit_amount 为字符串格式积分或 None
    """
    request_body = {
        "metadata": {
            "ideType": "ANTIGRAVITY"
        }
    }

    # 默认 antigravity 地址时按 sandbox → daily → prod 降级；
    # 自定义地址（如反代）不降级。408/429/5xx 或连接异常才尝试下一个 host，
    # 非 429 的 4xx 直接失败（与原有行为一致）。
    response = None
    last_error: Optional[Exception] = None
    for base_url in antigravity_host_candidates(api_base_url):
        request_url = f"{base_url.rstrip('/')}/v1internal:loadCodeAssist"

        log.debug(f"[loadCodeAssist] Fetching project_id from: {request_url}")
        log.debug(f"[loadCodeAssist] Request body: {request_body}")

        try:
            response = await post_async(
                request_url,
                json=request_body,
                headers=headers,
                timeout=30.0,
                proxy_url=proxy_url, transport="antigravity",
            )
        except Exception as e:
            last_error = e
            log.warning(
                f"[loadCodeAssist] {base_url} 连接异常，尝试下一个 host: {type(e).__name__}: {e}"
            )
            continue

        log.debug(f"[loadCodeAssist] Response status: {response.status_code}")

        if response.status_code == 200:
            break
        if response.status_code in (408, 429) or response.status_code >= 500:
            log.warning(
                f"[loadCodeAssist] {base_url} 返回 {response.status_code}，尝试下一个 host"
            )
            last_error = Exception(
                f"HTTP {response.status_code}: {response.text[:200]}"
            )
            response = None
            continue
        # 非 429 的 4xx 不降级，交给下面的统一失败处理
        break

    if response is None:
        raise last_error  # type: ignore[misc]

    if response.status_code == 200:
        data = response.json()
        log.debug(f"[loadCodeAssist] Response JSON keys: {list(data.keys())}")

        # 提取订阅等级 - 优先使用 paidTier（更准确反映实际权益）
        paid_tier = data.get("paidTier", {})
        current_tier = data.get("currentTier", {})
        available_credits = paid_tier.get("availableCredits", []) if isinstance(paid_tier, dict) else []

        # 记录账号受限情况（VALIDATION_REQUIRED / RESTRICTED_AGE 等）
        ineligible_tiers = data.get("ineligibleTiers") or []
        if ineligible_tiers:
            reasons = [t.get("reasonCode") for t in ineligible_tiers if isinstance(t, dict)]
            log.info(f"[loadCodeAssist] Account has ineligibleTiers: {reasons}")

        _check_project_eligibility(data)

        # tier 映射：name 优先（如 "Google AI Ultra"），id 兜底；未知不再谎报为 pro
        subscription_tier = None
        if isinstance(paid_tier, dict) and (paid_tier.get("id") or paid_tier.get("name")):
            subscription_tier = _map_tier(paid_tier.get("name"), paid_tier.get("id"), is_paid=True)
            log.info(
                f"[loadCodeAssist] Found paidTier: name={paid_tier.get('name')!r} "
                f"id={paid_tier.get('id')!r} -> {subscription_tier}"
            )
        elif isinstance(current_tier, dict) and (current_tier.get("id") or current_tier.get("name")):
            subscription_tier = _map_tier(current_tier.get("name"), current_tier.get("id"), is_paid=False)
            log.info(
                f"[loadCodeAssist] Found currentTier: name={current_tier.get('name')!r} "
                f"id={current_tier.get('id')!r} -> {subscription_tier}"
            )

        # 提取积分数量（如果返回了 availableCredits）
        credit_amount = None
        if isinstance(available_credits, list) and available_credits:
            first_credit = available_credits[0]
            if isinstance(first_credit, dict):
                credit_amount = first_credit.get("creditAmount")
                if credit_amount is not None:
                    log.info(f"[loadCodeAssist] Found creditAmount: {credit_amount}")

        # 检查是否有 currentTier（表示用户已激活）
        if current_tier:
            log.info("[loadCodeAssist] User is already activated")

            # 使用服务器返回的 project_id
            project_id = data.get("cloudaicompanionProject")
            if project_id:
                log.info(f"[loadCodeAssist] Successfully fetched project_id: {project_id}, tier: {subscription_tier}")
                return project_id, subscription_tier, credit_amount

            log.warning("[loadCodeAssist] No project_id in response")
            return None, subscription_tier, credit_amount
        else:
            log.info("[loadCodeAssist] User not activated yet (no currentTier)")
            return None, None, credit_amount
    else:
        log.warning(f"[loadCodeAssist] Failed: HTTP {response.status_code}")
        raise Exception(f"HTTP {response.status_code}: {response.text[:200]}")


async def _try_onboard_user(
    api_base_url: str,
    headers: dict,
    proxy_url: Any = ...,
) -> Optional[str]:
    """
    尝试通过 onboardUser 获取 project_id（长时间运行操作，需要轮询）

    Returns:
        project_id 或 None
    """
    request_url = f"{api_base_url.rstrip('/')}/v1internal:onboardUser"

    # 首先需要获取用户的 tier 信息
    tier_id = await _get_onboard_tier(api_base_url, headers, proxy_url=proxy_url)
    if not tier_id:
        log.error("[onboardUser] Failed to determine user tier")
        return None

    log.info(f"[onboardUser] User tier: {tier_id}")

    # 构造 onboardUser 请求
    # 注意：FREE tier 不应该包含 cloudaicompanionProject
    request_body = {
        "tierId": tier_id,
        "metadata": {
            "ideType": "ANTIGRAVITY",
            "platform": "PLATFORM_UNSPECIFIED",
            "pluginType": "GEMINI"
        }
    }

    log.debug(f"[onboardUser] Request URL: {request_url}")
    log.debug(f"[onboardUser] Request body: {request_body}")

    # onboardUser 是长时间运行操作，需要轮询
    # 最多等待 10 秒（5 次 * 2 秒）
    max_attempts = 5
    attempt = 0

    while attempt < max_attempts:
        attempt += 1
        log.debug(f"[onboardUser] Polling attempt {attempt}/{max_attempts}")

        response = await post_async(
            request_url,
            json=request_body,
            headers=headers,
            timeout=30.0,
            proxy_url=proxy_url, transport="antigravity",
        )

        log.debug(f"[onboardUser] Response status: {response.status_code}")

        if response.status_code == 200:
            data = response.json()
            log.debug(f"[onboardUser] Response data: {data}")

            # 检查长时间运行操作是否完成
            if data.get("done"):
                log.info("[onboardUser] Operation completed")

                # 从响应中提取 project_id
                response_data = data.get("response", {})
                project_obj = response_data.get("cloudaicompanionProject", {})

                if isinstance(project_obj, dict):
                    project_id = project_obj.get("id")
                elif isinstance(project_obj, str):
                    project_id = project_obj
                else:
                    project_id = None

                if project_id:
                    log.info(f"[onboardUser] Successfully fetched project_id: {project_id}")
                    return project_id
                else:
                    log.warning("[onboardUser] Operation completed but no project_id in response")
                    return None
            else:
                log.debug("[onboardUser] Operation still in progress, waiting 2 seconds...")
                await asyncio.sleep(2)
        else:
            log.warning(f"[onboardUser] Failed: HTTP {response.status_code}")
            raise Exception(f"HTTP {response.status_code}: {response.text[:200]}")

    log.error("[onboardUser] Timeout: Operation did not complete within 10 seconds")
    return None


async def _get_onboard_tier(
    api_base_url: str,
    headers: dict,
    proxy_url: Any = ...,
) -> Optional[str]:
    """
    从 loadCodeAssist 响应中获取用户应该注册的 tier

    Returns:
        tier_id (如 "FREE", "STANDARD", "LEGACY") 或 None
    """
    request_url = f"{api_base_url.rstrip('/')}/v1internal:loadCodeAssist"
    request_body = {
        "metadata": {
            "ideType": "ANTIGRAVITY",
            "platform": "PLATFORM_UNSPECIFIED",
            "pluginType": "GEMINI"
        }
    }

    log.debug(f"[_get_onboard_tier] Fetching tier info from: {request_url}")

    response = await post_async(
        request_url,
        json=request_body,
        headers=headers,
        timeout=30.0,
        proxy_url=proxy_url, transport="antigravity",
    )

    if response.status_code == 200:
        data = response.json()
        log.debug(f"[_get_onboard_tier] Response data: {data}")

        _check_project_eligibility(data)

        # 查找默认的 tier
        allowed_tiers = data.get("allowedTiers", [])
        for tier in allowed_tiers:
            if tier.get("isDefault"):
                tier_id = tier.get("id")
                log.info(f"[_get_onboard_tier] Found default tier: {tier_id}")
                return tier_id

        # 如果没有默认 tier，使用 LEGACY 作为回退
        log.warning("[_get_onboard_tier] No default tier found, using LEGACY")
        return "LEGACY"
    else:
        log.error(f"[_get_onboard_tier] Failed to fetch tier info: HTTP {response.status_code}")
        return None
