"""Production regression: fast older models and an independent Gemini 4 limit."""
import asyncio
import json
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import Response

import src.api.antigravity as api
from src.antigravity_ttft import FirstOutputBudget, buffered_post
from test_antigravity_capacity_fallback import CAPACITY_BODY
from test_antigravity_model_fallback import _patch_common

CHAIN = ['gemini-2.5-flash-lite', 'gemini-3.1-flash-lite', 'gemini-4-hydrogen-low']
FRAME = 'data: {"response":{"candidates":[{"content":{"parts":[{"text":"ok"}]}}]}}'


@pytest.fixture
def setup(monkeypatch):
    _patch_common(monkeypatch, CHAIN, max_retries=1, ttft_seconds=15)
    monkeypatch.setattr(api, 'get_retry_config', AsyncMock(return_value={
        'retry_enabled': True, 'max_retries': 1, 'retry_interval': 0,
        'text_codes': [429, 502, 503],
    }))
    monkeypatch.setattr(api.credential_manager, 'get_valid_credential', AsyncMock(
        return_value=('A', {'access_token': 'A', 'project_id': 'project'})))
    recorder = AsyncMock()
    monkeypatch.setattr(api, 'get_billing_recorder', AsyncMock(return_value=recorder))
    return recorder


@pytest.mark.parametrize('streaming', [False, True])
@pytest.mark.parametrize('failure', ['capacity', 'timeout', 'connect'])
async def test_old_models_reach_gemini4_without_repeating(monkeypatch, setup, streaming, failure):
    monkeypatch.setattr(api, 'FAST_GEMINI_FIRST_OUTPUT_SECONDS', .02)
    seen, closed, deadlines = [], [], []

    async def execute(payload, deadline):
        model = payload['model']
        if failure != "timeout":
            assert seen == closed
        seen.append(model)
        deadlines.append(deadline.seconds)
        deadline.start()
        if model != CHAIN[-1]:
            if failure == 'timeout':
                await asyncio.Event().wait()
            if failure == 'connect':
                raise httpx.ConnectError('proxy tunnel failed')
            return httpx.Response(503, content=CAPACITY_BODY)
        deadline.stop()
        return httpx.Response(200, json={'candidates': []})

    async def post(json, first_output_deadline, **kwargs):
        if json['model'] == CHAIN[-1]:
            assert kwargs['timeout'] == 60
        try:
            return await execute(json, first_output_deadline)
        finally:
            closed.append(json['model'])

    async def stream(body, first_output_deadline, **kwargs):
        if body['model'] == CHAIN[-1]:
            assert kwargs['idle_timeout'] == 60
        try:
            result = await execute(body, first_output_deadline)
            if result.status_code != 200:
                yield Response(result.content, result.status_code)
            else:
                yield FRAME
                yield 'data: [DONE]'
        finally:
            closed.append(body['model'])

    monkeypatch.setattr(api, 'post_async', post)
    monkeypatch.setattr(api, 'stream_post_async', stream)
    body = {'model': CHAIN[0], 'request': {'contents': []}}
    if streaming:
        result = [item async for item in api.stream_request(body)]
        assert result == [FRAME, 'data: [DONE]']
    else:
        assert (await api.non_stream_request(body)).status_code == 200
    assert seen == CHAIN
    if failure == 'timeout':
        assert closed == [CHAIN[-1]]
    else:
        assert closed == CHAIN
    assert deadlines == [.02, .02, 60]
    setup.record.assert_awaited_once()
    bill = setup.record.await_args.kwargs
    assert bill['success'] and bill['model'] == CHAIN[-1]
    reason = {'capacity': 'capacity_503', 'timeout': 'ttft_timeout', 'connect': 'transport_error'}[failure]
    assert [e['reason'] for e in bill['model_fallback']['events']] == [reason, reason]


@pytest.mark.parametrize('streaming', [False, True])
@pytest.mark.parametrize('failure', ['timeout', 'connect', 'admission', 'http_error', 'cooldown'])
async def test_alternate_failure_continues_chain(monkeypatch, setup, streaming, failure):
    import src.antigravity_pacing as pacing
    monkeypatch.setattr(api, 'FAST_GEMINI_FIRST_OUTPUT_SECONDS', .025)
    a = ('A', {'access_token': 'A', 'project_id': 'project'})
    b = ('B', {'access_token': 'B', 'project_id': 'project'})
    monkeypatch.setattr(api, 'alternate_account', AsyncMock(return_value=b))
    monkeypatch.setattr(api.credential_manager, 'get_valid_credential', AsyncMock(return_value=a))
    if failure == 'cooldown':
        monkeypatch.setattr(api, '_text_credential_is_available', AsyncMock(side_effect=lambda name, model: name != 'B'))
    if failure == 'admission':
        acquire = pacing.acquire_paced_credential_slot
        async def slot(name, **kwargs):
            if name == 'B':
                raise pacing.CredentialSlotWaitTimeout(name)
            return await acquire(name, **kwargs)
        monkeypatch.setattr(pacing, 'acquire_paced_credential_slot', slot)
        monkeypatch.setattr(api, '_MAX_ALTERNATE_RESELECTS', 0)
    sent = []
    async def post(json=None, body=None, first_output_deadline=None, **kwargs):
        model = (json or body)['model']
        account = kwargs['headers']['Authorization'].split()[-1]
        sent.append((model, account))
        first_output_deadline.start()
        if model == CHAIN[0]:
            if account == 'A':
                return httpx.Response(429, json={'error':'rate limit'})
            if failure == 'timeout':
                await asyncio.Event().wait()
            if failure == 'http_error':
                return httpx.Response(502, json={'error': 'upstream unavailable'})
            raise httpx.ConnectError('no response')
        first_output_deadline.stop()
        return httpx.Response(200, json={'candidates': []})
    async def stream(**kwargs):
        result = await post(**kwargs)
        if result.status_code != 200:
            yield Response(result.content, result.status_code)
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
    assert sent[-1][0] == CHAIN[1]
    setup.record.assert_awaited_once()
    assert setup.record.await_args.kwargs['success']


@pytest.mark.parametrize('streaming', [False, True])
async def test_gemini4_terminal_timeout_does_not_retry(monkeypatch, setup, streaming):
    monkeypatch.setattr(api, 'GEMINI4_REQUEST_TIMEOUT_SECONDS', .025)
    closed = []
    async def post(first_output_deadline, **kwargs):
        first_output_deadline.start()
        try:
            await asyncio.Event().wait()
        finally:
            closed.append(True)
    async def stream(**kwargs):
        await post(**kwargs)
        yield FRAME
    monkeypatch.setattr(api, 'post_async', post)
    monkeypatch.setattr(api, 'stream_post_async', stream)
    body = {'model': CHAIN[-1], 'request': {'contents': []}}
    if streaming:
        result, = [x async for x in api.stream_request(body)]
    else:
        result = await api.non_stream_request(body)
    assert result.status_code == 504 and closed == [True]
    setup.record.assert_awaited_once()


async def test_retry_deadlines_share_one_absolute_budget():
    budget = FirstOutputBudget(.1)
    first = budget.deadline()
    async with first.timer:
        first.start()
        expires = first.timer.when()
        first.stop()
    second = budget.deadline()
    async with second.timer:
        second.start()
        assert second.timer.when() == expires
        second.stop()


async def test_slow_503_body_cannot_bypass_fast_deadline():
    class SlowError(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'{"error":'
            await asyncio.Event().wait()
    transport = httpx.MockTransport(lambda req: httpx.Response(503, stream=SlowError()))
    deadline = FirstOutputBudget(.02, wait_for_error_body=True).deadline()
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(TimeoutError):
            async with deadline.timer:
                await buffered_post(client, 'POST', 'http://test', deadline)


async def test_gemini4_nonstream_total_timeout_after_first_byte(monkeypatch, setup):
    monkeypatch.setattr(api, 'GEMINI4_REQUEST_TIMEOUT_SECONDS', .025)
    async def post(first_output_deadline, **kwargs):
        first_output_deadline.start()
        first_output_deadline.stop()  # A partial body must not extend total 60s.
        await asyncio.Event().wait()
    monkeypatch.setattr(api, 'post_async', post)
    response = await api.non_stream_request({'model': CHAIN[-1], 'request': {'contents': []}})
    assert response.status_code == 504
    setup.record.assert_awaited_once()


async def test_gemini4_active_stream_still_disconnects_at_total_limit(monkeypatch, setup):
    monkeypatch.setattr(api, 'GEMINI4_REQUEST_TIMEOUT_SECONDS', .025)
    closed = []
    async def stream(first_output_deadline, **kwargs):
        first_output_deadline.start()
        try:
            yield FRAME
            await asyncio.Event().wait()
        finally:
            closed.append(True)
    monkeypatch.setattr(api, 'stream_post_async', stream)
    result = [x async for x in api.stream_request({'model': CHAIN[-1], 'request': {'contents': []}})]
    assert result[0] == FRAME
    assert result[1].status_code == 504
    assert closed == [True]
    setup.record.assert_awaited_once()


@pytest.mark.parametrize('streaming', [False, True])
async def test_does_not_wait_for_late_503(monkeypatch, setup, streaming):
    """Do not wait for 503 in the foreground; observe its real outcome later."""
    monkeypatch.setattr(api, 'FAST_GEMINI_FIRST_OUTPUT_SECONDS', .02)
    cancelled, returned_503 = [], []
    async def post(json=None, body=None, first_output_deadline=None, **kwargs):
        model = (json or body)['model']
        first_output_deadline.start()
        if model != CHAIN[-1]:
            try:
                await asyncio.sleep(.3)  # Scale the real 30-second error delay.
                returned_503.append(model)
                return httpx.Response(503, content=CAPACITY_BODY)
            except asyncio.CancelledError:
                cancelled.append(model)
                raise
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
    async with asyncio.timeout(.25):
        if streaming:
            assert [x async for x in api.stream_request(body)] == [FRAME, 'data: [DONE]']
        else:
            assert (await api.non_stream_request(body)).status_code == 200
    assert cancelled == []
    assert returned_503 == []
    from src.late_response import _pending
    await asyncio.gather(*list(_pending))
    assert returned_503 == CHAIN[:2]
    assert cancelled == []
    setup.record.assert_awaited_once()
