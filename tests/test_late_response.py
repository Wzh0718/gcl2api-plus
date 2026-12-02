"""Foreground deadlines must preserve real late account outcomes and ownership."""
import asyncio
from contextvars import ContextVar
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import Response

import src.api.antigravity as api
import src.late_response as late
from src.antigravity_ttft import FirstOutputBudget, FirstOutputTimeoutError
from test_gemini_fast_fallback import setup, CHAIN, FRAME
from test_antigravity_capacity_fallback import CAPACITY_BODY


@pytest.mark.parametrize('streaming', [False, True])
@pytest.mark.parametrize('status', [200, 429, 503])
async def test_late_result_updates_original_account_once_without_rebilling(monkeypatch, setup, streaming, status):
    monkeypatch.setattr(api, 'FAST_GEMINI_FIRST_OUTPUT_SECONDS', .02)
    released = asyncio.Event()
    closed = []
    ownership = ContextVar('test_slot_owner', default=None)
    acquire_tasks = {}
    import src.antigravity_pacing as pacing
    async def acquire(name, **kwargs):
        owner = asyncio.current_task()
        ownership.set(owner)
        acquire_tasks[owner] = name
        return type('Admission', (), {'waited': 0, 'started': lambda s: None, 'close': lambda s: None})()
    def release(name):
        assert ownership.get() is asyncio.current_task()
        closed.append((name, asyncio.current_task()))
    monkeypatch.setattr(pacing, 'acquire_paced_credential_slot', acquire)
    monkeypatch.setattr(pacing, 'release_credential_slot', release)
    monkeypatch.setattr(api, 'release_dynamic_warmup_slot', AsyncMock())
    late_result = AsyncMock()
    monkeypatch.setattr(api, '_record_late_outcome', late_result)
    async def post(json=None, body=None, first_output_deadline=None, **kwargs):
        model = (json or body)['model']
        first_output_deadline.start()
        if model == CHAIN[0]:
            await released.wait()
            return httpx.Response(status, content=CAPACITY_BODY if status == 503 else b'{"ok":true}')
        first_output_deadline.stop()
        return httpx.Response(200, json={'candidates': []})
    async def stream(**kwargs):
        response = await post(**kwargs)
        if response.status_code != 200:
            yield Response(response.content, response.status_code)
        else:
            yield FRAME
            yield 'data: [DONE]'
    monkeypatch.setattr(api, 'post_async', post)
    monkeypatch.setattr(api, 'stream_post_async', stream)
    body = {'model': CHAIN[0], 'request': {'contents': []}}
    if streaming:
        assert [x async for x in api.stream_request(body)] == [FRAME, 'data: [DONE]']
    else:
        assert (await api.non_stream_request(body)).status_code == 200
    assert len(closed) == 1  # Winner released; original still owns its slot.
    assert len(late._pending) == 1
    late_result.assert_not_awaited()
    setup.record.assert_awaited_once()
    released.set()
    await asyncio.gather(*list(late._pending))
    late_result.assert_awaited_once()
    name, model, result, _ = late_result.await_args.args
    assert name == 'A' and model == CHAIN[0] and result.status_code == status
    assert len(closed) == 2 and not late._pending
    setup.record.assert_awaited_once()


async def test_late_error_uses_failure_policy_not_billing(monkeypatch, setup):
    demote = AsyncMock()
    record = AsyncMock()
    monkeypatch.setattr(api, '_demote_capacity_account', demote)
    monkeypatch.setattr(api, 'record_api_call_error', record)
    await api._record_late_outcome('original', CHAIN[0], httpx.Response(503, content=CAPACITY_BODY), 32)
    demote.assert_awaited_once_with('original')
    assert record.await_args.args[1:3] == ('original', 503)
    assert record.await_args.kwargs['model_name'] == CHAIN[0]
    assert record.await_args.kwargs['upstream_seconds'] == 32
    setup.record.assert_not_awaited()


async def test_late_success_preserves_newer_failure_state(tmp_path, monkeypatch):
    from src.storage.sqlite_manager import SQLiteManager
    from src.credential_manager import CredentialManager
    from types import SimpleNamespace
    monkeypatch.setenv('CREDENTIALS_DIR', str(tmp_path))
    storage = SQLiteManager()
    await storage.initialize()
    try:
        await storage.store_credential('a.json', {'access_token':'t'}, mode='antigravity')
        await storage.update_credential_state('a.json', {
            'disabled': True, 'error_codes': [403], 'error_messages': {'403':'newer ban'},
            'model_cooldowns': {CHAIN[0]: 9999999999}, 'transient_hold_until':9999999999,
        }, mode='antigravity')
        import sqlite3
        with sqlite3.connect(storage._db_path) as db:
            db.execute("UPDATE antigravity_credentials SET transient_hold_until=9999999999 WHERE filename='a.json'")
        manager = CredentialManager()
        manager._initialized = True
        manager._storage_adapter = SimpleNamespace(_backend=storage)
        await manager.record_api_call_result('a.json', True, mode='antigravity', model_name=CHAIN[0], record_error_state=False)
        state = await storage.get_credential_state('a.json', mode='antigravity')
        assert state['disabled'] and state['error_codes'] == [403]
        import sqlite3
        import json
        with sqlite3.connect(storage._db_path) as db:
            errors, hold = db.execute("SELECT error_messages, transient_hold_until FROM antigravity_credentials WHERE filename='a.json'").fetchone()
        assert json.loads(errors)['403'] == 'newer ban'
        assert state['model_cooldowns'][CHAIN[0]] == 9999999999
        assert hold == 9999999999
        assert state['last_success'] > 0
    finally:
        await storage.close()


async def test_bounded_observer_releases_silent_upstream(monkeypatch):
    monkeypatch.setattr(late, 'LATE_RESPONSE_MAX_SECONDS', .05)
    closed = asyncio.Event()
    async def producer():
        budget = FirstOutputBudget(.01)
        budget.observer = late.current_observation.get()
        budget.model, budget.target = CHAIN[:2]
        deadline = budget.deadline()
        deadline.start()
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()
    with pytest.raises(FirstOutputTimeoutError):
        await late.observed_request(producer)
    assert not closed.is_set()
    await asyncio.wait_for(closed.wait(), .3)
    await asyncio.sleep(0)
    assert not late._pending


async def test_full_observer_pool_cancels_instead_of_leaking(monkeypatch):
    monkeypatch.setattr(late, 'MAX_LATE_RESPONSES', 0)
    closed = []
    async def producer():
        state = late.current_observation.get()
        state.arm(asyncio.get_running_loop().time() + .01, CHAIN[0], CHAIN[1])
        try:
            await asyncio.Event().wait()
        finally:
            closed.append(True)
    with pytest.raises(FirstOutputTimeoutError):
        await late.observed_request(producer)
    assert closed == [True] and not late._pending


async def test_client_cancellation_cancels_foreground_not_detaches():
    started, closed = asyncio.Event(), asyncio.Event()
    async def producer():
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()
    task = asyncio.create_task(late.observed_request(producer))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert closed.is_set() and not late._pending


async def test_late_http_timing_cannot_overwrite_winner():
    from src.request_timing import RequestTiming, request_timing, _TimedStream
    state = RequestTiming()
    token = request_timing.set(state)
    release = asyncio.Event()
    async def producer():
        observation = late.current_observation.get()
        observation.arm(asyncio.get_running_loop().time() + .01, CHAIN[0], CHAIN[1])
        class Body(httpx.AsyncByteStream):
            async def __aiter__(self):
                await release.wait()
                yield b'late result'
        stream = _TimedStream(Body(), state, 0)
        async for _ in stream:
            assert request_timing.get() is None
    try:
        with pytest.raises(FirstOutputTimeoutError):
            await late.observed_request(producer)
        state.upstream_first_byte_seconds = 1.0
        state.upstream_response_seconds = 2.0
        release.set()
        await asyncio.gather(*list(late._pending))
        assert state.upstream_first_byte_seconds == 1.0
        assert state.upstream_response_seconds == 2.0
    finally:
        request_timing.reset(token)


async def test_empty_late_stream_never_retries(monkeypatch, setup):
    monkeypatch.setattr(api, 'FAST_GEMINI_FIRST_OUTPUT_SECONDS', .02)
    released = asyncio.Event()
    calls = []
    async def stream(body=None, json=None, first_output_deadline=None, **kwargs):
        model = (body or json)['model']
        calls.append(model)
        first_output_deadline.start()
        if model == CHAIN[0]:
            await released.wait()
            return
        yield FRAME
        yield 'data: [DONE]'
    monkeypatch.setattr(api, 'stream_post_async', stream)
    assert [x async for x in api.stream_request({'model': CHAIN[0], 'request': {'contents': []}})] == [FRAME, 'data: [DONE]']
    released.set()
    await asyncio.gather(*list(late._pending))
    assert calls == CHAIN[:2]
    setup.record.assert_awaited_once()


async def test_observed_stream_preserves_consumer_backpressure():
    advanced = []
    finalized = []
    async def source():
        try:
            yield 'first'
            advanced.append(True)
        finally:
            finalized.append(True)
    stream = late.observed_stream(source)
    assert await anext(stream) == 'first'
    await asyncio.sleep(0)
    assert not advanced
    await stream.aclose()
    assert finalized == [True]
