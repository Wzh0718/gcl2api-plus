"""Bounded request timing without retaining bodies or completed requests."""
import asyncio
from contextlib import asynccontextmanager, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field
import time
import uuid

import httpx
from starlette.responses import JSONResponse

from log import log


@dataclass(slots=True)
class RequestTiming:
    timing_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    started: float = field(default_factory=time.monotonic)
    upstream_first_byte_seconds: float | None = None
    downstream_first_byte_seconds: float | None = None
    response_total_seconds: float | None = None
    upstream_response_seconds: float | None = None
    downstream_send_seconds: float | None = None
    # 上游模型调用次数（含重试、换号、容量退避）。同一请求只落一行，
    # 这个计数让列表能标出「×N」，不必保存逐次重试历史。
    upstream_attempts: int = 0
    body_first_byte_seconds: float | None = None
    body_receive_seconds: float | None = None
    event_loop_lag_max_seconds: float | None = None
    monitor: object = None
    defer_monitor_insert: bool = False
    pending_monitor_row: dict | None = None
    stages: dict = field(default_factory=dict)
    phase_ms: dict = field(default_factory=dict)
    parameters: dict = field(default_factory=dict)
    request_info: dict = field(default_factory=dict)
    # 调用监控行：record() 时组装，等 finish_timing() 补齐计时后一次性入库，
    # 避免「先 INSERT 再 UPDATE 同一行」两次事务（见 src/call_monitor.py）。
    call_row: dict | None = None
    call_details: dict | None = None
    # 响应体已经发给客户端之后才需要做的收尾工作（计费等），
    # 由中间件在 send 完成之后执行，避免挡在客户端拿到响应的关键路径上。
    post_send_callbacks: list = field(default_factory=list)

    def details(self):
        details = {"stages": dict(self.stages), "parameters": dict(self.parameters),
                   "request": dict(self.request_info), "phase_ms": dict(self.phase_ms)}
        # 只在真的重试过时写，单次请求的行结构与历史记录保持一致。
        if self.upstream_attempts > 1:
            details["attempts"] = self.upstream_attempts
        ingress = {}
        if self.body_receive_seconds is not None:
            ingress.update(
                body_first_byte_seconds=self.body_first_byte_seconds,
                body_receive_seconds=self.body_receive_seconds,
                event_loop_lag_max_seconds=self.event_loop_lag_max_seconds or 0.0,
            )
        elif self.event_loop_lag_max_seconds is not None and self.event_loop_lag_max_seconds > 0:
            ingress["event_loop_lag_max_seconds"] = self.event_loop_lag_max_seconds
        if ingress:
            details["ingress"] = ingress
        return details


request_timing: ContextVar[RequestTiming | None] = ContextVar('request_timing', default=None)

# Only active timing states are held briefly; no request objects or bodies are retained
# after the request finishes.
_inflight_requests = 0
_active_timing_states: dict[int, RequestTiming] = {}
_event_loop_probe_handle: asyncio.TimerHandle | None = None
_EVENT_LOOP_PROBE_SECONDS = 0.1
REQUEST_TIMEOUT_SECONDS = 60 * 60


_next_slow_log = 0.0


def _event_loop_probe(loop, deadline: float) -> None:
    global _event_loop_probe_handle
    if not _active_timing_states:
        _event_loop_probe_handle = None
        return
    now = loop.time()
    lag = max(0.0, now - deadline)
    if lag:
        for state in tuple(_active_timing_states.values()):
            state.event_loop_lag_max_seconds = max(
                state.event_loop_lag_max_seconds or 0.0, lag
            )
    next_deadline = max(deadline + _EVENT_LOOP_PROBE_SECONDS,
                        now + _EVENT_LOOP_PROBE_SECONDS)
    _event_loop_probe_handle = loop.call_at(
        next_deadline, _event_loop_probe, loop, next_deadline
    )


def _register_timing_state(state: RequestTiming) -> None:
    global _event_loop_probe_handle
    _active_timing_states[id(state)] = state
    if _event_loop_probe_handle is None or _event_loop_probe_handle.cancelled():
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _EVENT_LOOP_PROBE_SECONDS
        _event_loop_probe_handle = loop.call_at(
            deadline, _event_loop_probe, loop, deadline
        )


def _unregister_timing_state(state: RequestTiming) -> None:
    global _event_loop_probe_handle
    _active_timing_states.pop(id(state), None)
    if not _active_timing_states and _event_loop_probe_handle is not None:
        _event_loop_probe_handle.cancel()
        _event_loop_probe_handle = None


@contextmanager
def measure_phase(name):
    """Accumulate elapsed milliseconds across attempts for a fixed call-site label."""
    state = request_timing.get()
    if state is None:
        yield
        return
    started = time.monotonic()
    try:
        yield
    finally:
        state.phase_ms[name] = state.phase_ms.get(name, 0.0) + (time.monotonic() - started) * 1000


_database_scope = ContextVar("database_timing_scope", default=None)


@contextmanager
def database_timing_scope(name):
    token = _database_scope.set(name)
    try:
        yield
    finally:
        _database_scope.reset(token)


def add_phase_ms(name, milliseconds):
    state = request_timing.get()
    if state is not None:
        state.phase_ms[name] = state.phase_ms.get(name, 0.0) + milliseconds


def measure_pg(operation):
    scope = _database_scope.get()
    return measure_phase(f"{scope}_pg_{operation}") if scope else nullcontext()


@asynccontextmanager
async def measured_db_lock(lock, wait_name, work_name):
    with measure_phase(wait_name):
        await lock.acquire()
    try:
        with measure_phase(work_name):
            yield
    finally:
        lock.release()


def _log_slow_request(state):
    global _next_slow_log
    total = state.response_total_seconds
    if total is None or total < 10 or not state.phase_ms:
        return
    now = time.monotonic()
    if now >= _next_slow_log:
        _next_slow_log = now + 10
        phases = " ".join(f"{name}={ms:.1f}" for name, ms in state.phase_ms.items())
        log.info(f"[SLOW_REQUEST] timing_id={state.timing_id} total_ms={total * 1000:.1f} phase_ms: {phases}")


def get_inflight_requests() -> int:
    """Current worker's active model API requests, including streaming responses."""
    return _inflight_requests


_STAGE_NAMES = frozenset({"body_first_byte", "body_received", "auth_started", "auth_finished", "api_started",
                          "first_upstream_send", "last_upstream_send", "last_upstream_data",
                          "billing_started", "billing_saved", "billing_enter", "recorder_lookup",
                          "post_enter", "post_exit", "usage_confirmed", "credential_saved",
                          "monitor_started", "monitor_finished"})


def defer_after_send(callback) -> bool:
    """把一段异步收尾工作推迟到响应发完之后执行。

    返回 False 表示当前没有计时上下文（例如测试直接调用 handler），调用方
    应自行 await，保持原有语义。
    """
    state = request_timing.get()
    if state is None:
        return False
    state.post_send_callbacks.append(callback)
    return True


async def _run_post_send_callbacks(state: RequestTiming) -> None:
    callbacks = state.post_send_callbacks
    state.post_send_callbacks = []
    for callback in callbacks:
        try:
            await callback()
        except Exception as exc:  # noqa: BLE001 - 收尾失败不能影响连接收尾
            log.warning(f'[REQUEST TIMING] post-send callback failed: {type(exc).__name__}')


def mark_stage(name, *, replace=False):
    state = request_timing.get()
    if state is not None and name in _STAGE_NAMES and (replace or name not in state.stages):
        state.stages[name] = time.monotonic() - state.started


def capture_request_parameters(body):
    """Fixed metadata only: never retain prompts, tool schemas, URLs or identifiers."""
    state = request_timing.get()
    if state is None:
        return
    if "mode" not in state.request_info:
        streaming = bool(body.get("stream"))
        state.request_info.update(transport="stream" if streaming else "non_stream",
                                  mode=_request_mode(body.get("model"), streaming))
    meta = {"stream": bool(body.get("stream")), "messages": len(body.get("messages") or []),
            "tools": len(body.get("tools") or [])}
    for name in ("max_tokens", "temperature", "top_p"):
        value = body.get(name)
        if isinstance(value, (int, float)):
            meta[name] = value
    raw_format = body.get("response_format")
    fmt = raw_format.get("type") if isinstance(raw_format, dict) else None
    if isinstance(fmt, str) and fmt in {"json_object", "json_schema", "text"}:
        meta["response_format"] = fmt
    state.parameters = meta


def _request_mode(model, streaming):
    if not streaming or not isinstance(model, str):
        return "normal"
    from src.utils import is_fake_streaming_model, is_anti_truncation_model
    if is_fake_streaming_model(model):
        return "fake_stream"
    if is_anti_truncation_model(model):
        return "anti_truncation"
    return "normal"


class _TimedStream(httpx.AsyncByteStream):
    def __init__(self, stream, state, started):
        self.stream = stream
        self.state = state
        self.started = started
        self.seen = False

    async def __aiter__(self):
        from src.late_response import is_detached
        async for chunk in self.stream:
            if chunk and not is_detached():
                elapsed = time.monotonic() - self.started
                if not self.seen:
                    self.seen = True
                    self.state.upstream_first_byte_seconds = elapsed
                # Last received data, not iterator teardown after downstream sends.
                self.state.upstream_response_seconds = elapsed
                self.state.stages["last_upstream_data"] = time.monotonic() - self.state.started
            yield chunk

    async def aclose(self):
        await self.stream.aclose()


_MODEL_CALL_MARKERS = (':generateContent', ':streamGenerateContent')


def is_model_api_call(url) -> bool:
    """模型推理 URL 过滤，计时钩子与原生传输共用同一判据。

    直接两次 ``in`` 判断，比 any() + 生成器少一次分配；这个函数每次上游
    尝试都会跑，保持和改动前的内联判断同样的成本。
    """
    if not url:
        return False
    return _MODEL_CALL_MARKERS[0] in url or _MODEL_CALL_MARKERS[1] in url


def timing_hook(url):
    """Measure model inference only; OAuth/credential probes must not overwrite it.

    Each attempt replaces the previous attempt's first-byte value. The downstream
    timer includes all preceding retries and queueing. Native transport includes
    the local helper hop, without changing its buffering or protocol.
    """
    state = request_timing.get()
    if state is None or not is_model_api_call(url):
        return None
    state.upstream_attempts += 1
    mark_stage("first_upstream_send")
    mark_stage("last_upstream_send", replace=True)
    started = time.monotonic()
    state.upstream_first_byte_seconds = None
    state.upstream_response_seconds = None

    async def on_response(response):
        response.stream = _TimedStream(response.stream, state, started)

    return on_response


def add_timing_hook(kwargs, url):
    hook = timing_hook(url)
    if hook is not None:
        hooks = dict(kwargs.get('event_hooks') or {})
        hooks['response'] = [*hooks.get('response', []), hook]
        kwargs['event_hooks'] = hooks


class RequestTimingMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        global _inflight_requests
        path = scope.get('path', '')
        if (scope['type'] != 'http' or scope.get('method') != 'POST'
                or not path.startswith(('/v1/', '/v1beta/', '/antigravity/v1/',
                                        '/antigravity/v1beta/', '/vertex/v1/', '/vertex/v1beta/'))):
            return await self.app(scope, receive, send)
        state = RequestTiming(defer_monitor_insert=True)
        if ":streamGenerateContent" in path or ":generateContent" in path:
            streaming = ":streamGenerateContent" in path
            model = path.split("/models/", 1)[-1].split(":", 1)[0]
            state.request_info = {"protocol": "gemini", "transport": "stream" if streaming else "non_stream",
                                  "mode": _request_mode(model, streaming)}
        else:
            protocol = ("openai_responses" if path.endswith("/responses") else
                        "anthropic" if path.endswith("/messages") else
                        "openai_images" if "/images/" in path else "openai_chat")
            state.request_info = {"protocol": protocol}
        token = request_timing.set(state)
        timing_registered = False
        response_started = False
        response_is_sse = False

        async def timed_receive():
            nonlocal timing_registered
            if not timing_registered:
                _register_timing_state(state)
                timing_registered = True
            message = await receive()
            if message["type"] == "http.request":
                if message.get("body") and state.body_first_byte_seconds is None:
                    state.body_first_byte_seconds = time.monotonic() - state.started
                    mark_stage("body_first_byte")
                if not message.get("more_body", False):
                    mark_stage("body_received")
                    if state.body_first_byte_seconds is not None:
                        state.body_receive_seconds = max(
                            0.0,
                            time.monotonic() - state.started - state.body_first_byte_seconds,
                        )
            return message

        async def timed_send(message):
            nonlocal response_started, response_is_sse
            if message['type'] == 'http.response.start':
                response_started = True
                response_is_sse = any(
                    name.lower() == b'content-type' and value.startswith(b'text/event-stream')
                    for name, value in message.get('headers', [])
                )
            if (message['type'] == 'http.response.body' and message.get('body')
                    and state.downstream_first_byte_seconds is None):
                state.downstream_first_byte_seconds = time.monotonic() - state.started
            if message['type'] == 'http.response.body':
                send_started = time.monotonic()
                try:
                    await send(message)
                finally:
                    # Sum only ASGI write calls; upstream waits between chunks are excluded.
                    state.downstream_send_seconds = (state.downstream_send_seconds or 0.0) + (time.monotonic() - send_started)
            else:
                await send(message)
            if message['type'] == 'http.response.body' and not message.get('more_body', False):
                state.response_total_seconds = time.monotonic() - state.started

        _inflight_requests += 1
        state.request_info["worker_inflight_at_entry"] = _inflight_requests
        try:
            deadline = asyncio.timeout(REQUEST_TIMEOUT_SECONDS)
            try:
                # One deadline for upload, authentication, retries and the entire stream.
                # Cancellation unwinds the app's upstream/lease cleanup before we return.
                async with deadline:
                    await self.app(scope, timed_receive, timed_send)
            except TimeoutError:
                if not deadline.expired():
                    raise
            if deadline.expired():
                state.request_info['timed_out'] = True
                log.warning(f'[REQUEST TIMEOUT] timing_id={state.timing_id} limit_seconds={REQUEST_TIMEOUT_SECONDS}')
                error = {'message': 'Request exceeded the 1 hour time limit.',
                         'type': 'timeout_error', 'code': 'request_timeout'}
                protocol = state.request_info['protocol']
                if protocol == 'gemini':
                    error = {'message': error['message'], 'code': 504, 'status': 'DEADLINE_EXCEEDED'}
                body = {'error': error}
                if protocol == 'anthropic':
                    body['type'] = 'error'
                headers = {'Connection': 'close'} if scope.get('http_version', '1.1') in ('1.0', '1.1') else {}
                response = JSONResponse(body, status_code=504, headers=headers)
                # A client that stopped reading must not keep timeout handling alive.
                try:
                    async with asyncio.timeout(5):
                        if not response_started:
                            await response(scope, receive, timed_send)
                        elif scope.get('http_version') == '2':
                            # HTTP/2 shares the connection: end only this stream. A
                            # plain ASGI return would leave Hypercorn's h2 buffer open.
                            chunk = b'event: error\ndata: ' + response.body + b'\n\n' if response_is_sse else b''
                            await send({'type': 'http.response.body', 'body': chunk, 'more_body': False})
                        # For HTTP/1, omit the final body so the server aborts the connection.
                except (TimeoutError, OSError):
                    pass
        finally:
            _inflight_requests -= 1
            if timing_registered:
                _unregister_timing_state(state)
            await _run_post_send_callbacks(state)
            request_timing.reset(token)
            _log_slow_request(state)
            # Finish telemetry inline after the response, including on disconnect.
            state.defer_monitor_insert = False
            if state.monitor is not None:
                try:
                    await state.monitor.finish_timing(state)
                except Exception as exc:
                    log.warning(f'[CALL MONITOR] timing update failed: {type(exc).__name__}')
                finally:
                    state.monitor = None
