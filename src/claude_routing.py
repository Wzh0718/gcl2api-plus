"""Request-scoped account routing for managed Antigravity API keys.

The legacy Claude names remain compatible with existing stored key bindings.
"""
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
from inspect import signature


@dataclass(frozen=True)
class ClaudeRoute:
    api_key_id: str
    credential_name: str | None
    prompt_fusion_mode: str = "inherit"
    allowed_model: str = ""
    # 已解析的最终策略（auto/lowest/off），不再保留 inherit
    thinking_policy: str = "auto"


_route: ContextVar[ClaudeRoute | None] = ContextVar('claude_account_route', default=None)


def current_api_key_id() -> str:
    route = _route.get()
    return route.api_key_id if route else 'env'


def bound_claude_credential() -> str | None:
    route = _route.get()
    return route.credential_name if route else None


def key_prompt_fusion_mode() -> str:
    route = _route.get()
    return route.prompt_fusion_mode if route else 'inherit'


def key_allowed_model() -> str:
    route = _route.get()
    return route.allowed_model if route else ''


def key_thinking_policy() -> str:
    """当前请求的最终思考策略（密钥覆盖 > 全局默认）。"""
    route = _route.get()
    return route.thinking_policy if route else 'auto'


def _check_model(route, model):
    if route and route.allowed_model and model != route.allowed_model:
        from fastapi import HTTPException
        raise HTTPException(403, f'该密钥仅允许执行模型：{route.allowed_model}')


def enforce_key_model(model: str) -> None:
    _check_model(_route.get(), model)


async def _load_route(api_key_id, model):
    existing = _route.get()
    if existing is not None and existing.api_key_id == api_key_id:
        return existing
    credential = None
    record = {}
    if api_key_id != 'env':
        from src.storage_adapter import get_storage_adapter
        from fastapi import HTTPException
        record = await (await get_storage_adapter()).get_api_key_record(api_key_id)
        if record is None:
            raise HTTPException(503, '调用方密钥路由配置不可用')
        credential = record.get('claude_credential_name') or None
    return ClaudeRoute(
        api_key_id,
        credential,
        record.get('prompt_fusion_mode', 'inherit'),
        record.get('allowed_model') or '',
        await _resolve_thinking_policy(record.get('thinking_policy')),
    )


async def _resolve_thinking_policy(key_value):
    """密钥级 inherit（或未设置）回落到全局配置。"""
    from src.thinking_policy import KEY_THINKING_POLICIES, normalize_policy
    if key_value in ('auto', 'lowest', 'off'):
        return key_value
    # 非法/未知的旧值同样按 inherit 处理，不让脏数据阻断请求
    if key_value not in KEY_THINKING_POLICIES:
        key_value = 'inherit'
    from config import get_model_thinking_policy
    return normalize_policy(await get_model_thinking_policy())


@asynccontextmanager
async def claude_route_scope(api_key_id, model):
    token = _route.set(await _load_route(api_key_id, model))
    try:
        yield
    finally:
        _route.reset(token)


def bind_claude_request(function):
    sig = signature(function)
    @wraps(function)
    async def wrapped(*args, **kwargs):
        arguments = sig.bind(*args, **kwargs)
        arguments.apply_defaults()
        async with claude_route_scope(arguments.arguments['api_key_id'], arguments.arguments.get('request_model') or arguments.arguments['body'].get('model', '')):
            enforce_key_model(arguments.arguments['body'].get('model', ''))
            return await function(*args, **kwargs)
    return wrapped


def bind_claude_stream(function):
    sig = signature(function)
    @wraps(function)
    async def wrapped(*args, **kwargs):
        arguments = sig.bind(*args, **kwargs)
        arguments.apply_defaults()
        route = await _load_route(arguments.arguments['api_key_id'], arguments.arguments.get('request_model') or arguments.arguments['body'].get('model', ''))
        _check_model(route, arguments.arguments['body'].get('model', ''))
        inner = function(*args, **kwargs)
        try:
            while True:
                # The first item and subsequent ASGI iteration may run in different tasks.
                # Bind only around advancement; never leave a ContextVar set across yield.
                token = _route.set(route)
                try:
                    item = await anext(inner)
                except StopAsyncIteration:
                    break
                finally:
                    _route.reset(token)
                yield item
        finally:
            token = _route.set(route)
            try:
                await inner.aclose()
            finally:
                _route.reset(token)
    return wrapped


def claude_routing_options(request_model: str, execution_model: str) -> dict:
    """Preserve the client model before normalization for routing and audit."""
    return {'request_model': request_model}
