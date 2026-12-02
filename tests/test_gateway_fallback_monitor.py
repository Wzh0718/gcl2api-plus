"""Local pool rejection retains the actual fallback path without UI changes."""
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import Response

import src.api.antigravity as api
import src.call_monitor as monitoring
from test_gemini_fast_fallback import setup, CHAIN
from test_antigravity_capacity_fallback import CAPACITY_BODY


@pytest.mark.parametrize('streaming', [False, True])
@pytest.mark.parametrize('path', ['capacity_503', 'capacity_window', 'no_credential', 'no_credential_earliest', 'direct_tail'])
async def test_pool_rejection_persists_chain(monkeypatch, setup, streaming, path):
    # Exercise the real monitor entrypoint, not a stub that could hide lost fields.
    monitor = monitoring.CallMonitor(object())
    persisted = AsyncMock()
    monkeypatch.setattr(monitor, '_enqueue', persisted)
    monkeypatch.setattr(monitor, '_maybe_cleanup', AsyncMock())
    monkeypatch.setattr(monitoring, 'get_call_monitor', AsyncMock(return_value=monitor))
    looked_up, sent = [], []
    async def credential(*, model_name, **kwargs):
        looked_up.append(model_name)
        if path == 'no_credential_earliest':
            import time
            from src.rate_limits import selection_retry_at
            selection_retry_at.set(time.time() + (30 if model_name == CHAIN[0] else 300))
        if path == 'capacity_503' and model_name != CHAIN[-1]:
            return 'A', {'access_token': 'A', 'project_id': 'project'}
        return None
    monkeypatch.setattr(api.credential_manager, 'get_valid_credential', credential)
    monkeypatch.setattr(api, 'capacity_window_remaining', lambda model: 10 if path == 'capacity_window' and model != CHAIN[-1] else 0)
    async def post(json=None, body=None, first_output_deadline=None, **kwargs):
        sent.append((json or body)['model'])
        return httpx.Response(503, content=CAPACITY_BODY)
    async def stream(**kwargs):
        response = await post(**kwargs)
        yield Response(response.content, response.status_code)
    monkeypatch.setattr(api, 'post_async', post)
    monkeypatch.setattr(api, 'stream_post_async', stream)
    original = CHAIN[-1] if path == 'direct_tail' else CHAIN[0]
    body = {'model': original, 'request': {'contents': []}}
    if streaming:
        response, = [item async for item in api.stream_request(body)]
    else:
        response = await api.non_stream_request(body)
    assert response.status_code == 429
    persisted.assert_awaited_once()
    row = persisted.await_args.args[0]
    assert row['request_model'] == original
    assert row['model_name'] == CHAIN[-1]
    assert row['credential_name'] == '' and row['total_cost'] == '0.00000000'
    assert row['gateway_seconds'] >= 0
    assert row['request_features']['rate_limit'] == {'source': 'gateway', 'reason': 'account_pool_unavailable'}
    if path == 'direct_tail':
        assert 'model_fallback' not in row['request_features']
    else:
        events = row['request_features']['model_fallback']['events']
        assert events == [
            {'from': CHAIN[0], 'to': CHAIN[1], 'reason': 'no_credential' if path == 'no_credential_earliest' else path},
            {'from': CHAIN[1], 'to': CHAIN[2], 'reason': 'no_credential' if path == 'no_credential_earliest' else path},
        ]
    assert sent == (CHAIN[:2] if path == 'capacity_503' else [])
    setup.record.assert_not_awaited()  # Monitoring must not add a bill.
