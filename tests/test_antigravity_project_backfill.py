"""凭证缺少 project_id 时的运行时补齐（loadCodeAssist → onboardUser）。"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import Response

from test_antigravity_model_fallback import _patch_common

from src import antigravity_project_backfill as backfill
from src.api import antigravity as agy


@pytest.fixture(autouse=True)
def _clean_backfill():
    backfill.reset_backfill_state()
    yield
    backfill.reset_backfill_state()


def _awaitable(value):
    async def _inner():
        return value

    return _inner()


@pytest.mark.asyncio
async def test_existing_project_id_is_used_without_upstream(monkeypatch):
    """已有 project_id 时不做任何上游调用，也不改写凭证。"""
    fetch = AsyncMock(return_value=("new-project", "free-tier"))
    monkeypatch.setattr("src.google_oauth_api.fetch_project_id_and_tier", fetch)
    data = {"access_token": "tok", "project_id": "keep-me"}

    assert await backfill.resolve_project_id("A.json", data) == "keep-me"
    fetch.assert_not_awaited()
    assert data["project_id"] == "keep-me"


@pytest.mark.asyncio
async def test_missing_project_id_is_backfilled_and_persisted(monkeypatch):
    """缺失时走一次上游补齐，并把结果写回凭证存储。"""
    fetch = AsyncMock(return_value=("filled-project", "free-tier"))
    monkeypatch.setattr("src.google_oauth_api.fetch_project_id_and_tier", fetch)
    monkeypatch.setattr("config.get_antigravity_api_url", AsyncMock(return_value="http://agy.test"))
    cas = AsyncMock(return_value=True)
    monkeypatch.setattr(
        "src.storage_adapter.get_storage_adapter",
        AsyncMock(return_value=SimpleNamespace(compare_and_swap_credential=cas)),
    )
    data = {"access_token": "tok", "project_id": ""}

    assert await backfill.resolve_project_id("B.json", data) == "filled-project"
    assert data["project_id"] == "filled-project"
    fetch.assert_awaited_once()
    cas.assert_awaited_once()
    assert cas.await_args.args[2]["project_id"] == "filled-project"


@pytest.mark.asyncio
async def test_backfill_failure_enters_negative_cache(monkeypatch):
    """补齐失败不清空账号，但窗口内不再重复打上游。"""
    fetch = AsyncMock(return_value=(None, None))
    monkeypatch.setattr("src.google_oauth_api.fetch_project_id_and_tier", fetch)
    monkeypatch.setattr("config.get_antigravity_api_url", AsyncMock(return_value="http://agy.test"))
    monkeypatch.setattr(
        "src.storage_adapter.get_storage_adapter",
        AsyncMock(return_value=SimpleNamespace(compare_and_swap_credential=AsyncMock())),
    )
    data = {"access_token": "tok", "project_id": ""}

    assert await backfill.resolve_project_id("C.json", data) == ""
    assert await backfill.resolve_project_id("C.json", data) == ""
    assert fetch.await_count == 1


@pytest.mark.asyncio
async def test_backfill_disabled_by_env(monkeypatch):
    """显式关闭补齐时直接按缺失处理。"""
    monkeypatch.setenv("ANTIGRAVITY_PROJECT_BACKFILL_ENABLED", "0")
    fetch = AsyncMock(return_value=("p", "free-tier"))
    monkeypatch.setattr("src.google_oauth_api.fetch_project_id_and_tier", fetch)

    assert await backfill.resolve_project_id("D.json", {"access_token": "tok"}) == ""
    fetch.assert_not_awaited()


@pytest.mark.asyncio
async def test_concurrent_callers_share_one_backfill(monkeypatch):
    """同一账号并发只打一次上游。"""
    async def slow_fetch(**kwargs):
        await asyncio.sleep(0.01)
        return "shared-project", "free-tier"

    monkeypatch.setattr("src.google_oauth_api.fetch_project_id_and_tier", slow_fetch)
    monkeypatch.setattr("config.get_antigravity_api_url", AsyncMock(return_value="http://agy.test"))
    monkeypatch.setattr(
        "src.storage_adapter.get_storage_adapter",
        AsyncMock(return_value=SimpleNamespace(compare_and_swap_credential=AsyncMock())),
    )
    calls = []
    original = slow_fetch

    async def counting_fetch(**kwargs):
        calls.append(1)
        return await original(**kwargs)

    monkeypatch.setattr("src.google_oauth_api.fetch_project_id_and_tier", counting_fetch)
    data = {"access_token": "tok", "project_id": ""}

    results = await asyncio.gather(
        backfill.resolve_project_id("E.json", data),
        backfill.resolve_project_id("E.json", data),
    )
    assert results == ["shared-project", "shared-project"]
    assert len(calls) == 1


PLAIN_503 = {"error": {"code": 503, "status": "UNAVAILABLE",
                       "message": "The service is currently unavailable."}}
CAPACITY_503 = {"error": {"code": 503, "status": "UNAVAILABLE",
                          "message": "No capacity available for model gemini-3.1-flash-lite",
                          "details": [{"@type": "type.googleapis.com/google.rpc.ErrorInfo",
                                       "reason": "MODEL_CAPACITY_EXHAUSTED",
                                       "metadata": {"error_number": "2010"}},
                                      {"@type": "type.googleapis.com/google.rpc.RetryInfo",
                                       "retryDelay": "39s"}]}}


async def _run_non_stream(monkeypatch, *, backup_project, backfill_result, body=None):
    """非流式链路：备选账号缺 project_id 时是否补齐后照常发送。"""
    model = "gemini-3.1-flash-lite"
    _patch_common(monkeypatch, [], max_retries=3)
    monkeypatch.setattr(agy, "get_antigravity_stream2nostream", AsyncMock(return_value=False))
    monkeypatch.setattr(agy, "get_retry_config", AsyncMock(return_value={
        "retry_enabled": True, "text_codes": [429, 502, 503], "max_retries": 3, "retry_interval": 0}))
    creds = [("A", {"access_token": "A", "project_id": "A"}),
             ("B", {"access_token": "B", "project_id": backup_project})]
    monkeypatch.setattr(agy.credential_manager, "get_valid_credential", AsyncMock(side_effect=creds))
    monkeypatch.setattr(agy, "_text_credential_is_available", AsyncMock(return_value=True))
    monkeypatch.setattr(
        "src.google_oauth_api.fetch_project_id_and_tier",
        AsyncMock(return_value=(backfill_result, "free-tier")),
    )
    monkeypatch.setattr("config.get_antigravity_api_url", AsyncMock(return_value="http://agy.test"))
    monkeypatch.setattr(
        "src.storage_adapter.get_storage_adapter",
        AsyncMock(return_value=SimpleNamespace(compare_and_swap_credential=AsyncMock())),
    )
    sent = []

    async def post(**kwargs):
        sent.append(kwargs["headers"]["Authorization"].split()[-1])
        return httpx.Response(503, json=body or PLAIN_503)

    monkeypatch.setattr(agy, "post_async", post)
    recorder = SimpleNamespace(record=AsyncMock())
    monkeypatch.setattr(agy, "get_billing_recorder", lambda: _awaitable(recorder))

    result = await agy.non_stream_request({"model": model, "request": {"contents": []}})
    trace = recorder.record.await_args.kwargs.get("text_account_retry") if recorder.record.await_args else None
    return result, sent, trace


@pytest.mark.asyncio
async def test_backup_without_project_is_backfilled_then_sent(monkeypatch):
    result, sent, trace = await _run_non_stream(
        monkeypatch, backup_project="", backfill_result="B-filled", body=PLAIN_503
    )
    assert sent == ["A", "B"]
    assert trace["state"] == "sent"
    assert result.status_code == 503


@pytest.mark.asyncio
async def test_backup_without_project_and_backfill_failure_is_not_sent(monkeypatch):
    result, sent, trace = await _run_non_stream(
        monkeypatch, backup_project="", backfill_result=None, body=PLAIN_503
    )
    assert sent == ["A"]
    assert trace["state"] == "not_sent"
    assert "status_code" not in trace["attempts"][1]
    assert result.status_code == 503


@pytest.mark.asyncio
async def test_capacity_503_still_retries_same_account_when_backfill_fails(monkeypatch):
    """容量型 503 且备选补不上时，仍保留原号补试一次。"""
    result, sent, trace = await _run_non_stream(
        monkeypatch, backup_project="", backfill_result=None, body=CAPACITY_503
    )
    assert sent == ["A", "A"]
    kinds = [attempt.get("kind") for attempt in trace["attempts"]]
    assert kinds == [None, None, "same_account"]
    assert result.status_code == 503


def test_hardcoded_default_project_constant_matches_auth_module():
    """兜底项目常量只允许有一处真值来源。"""
    from src import auth

    assert backfill.DEFAULT_PROJECT_ID == auth.DEFAULT_PROJECT_ID


@pytest.mark.parametrize(
    "credential_data,upstream,expected_prefix",
    [
        ({"project_id": ""}, "up-1", "project_missing"),
        ({"project_id": backfill.DEFAULT_PROJECT_ID}, "up-1", "project_default"),
        ({"project_id": "old", "project_source": "default"}, "up-1", "project_default"),
        ({"project_id": "old"}, "up-1", "project_drift"),
        ({"project_id": "same"}, "same", ""),
        ({"project_id": "same"}, "", ""),
    ],
)
def test_project_drift_notes(credential_data, upstream, expected_prefix):
    from src.antigravity_account_health import _project_drift_note

    note = _project_drift_note("x.json", credential_data, upstream)
    assert note.startswith(expected_prefix) if expected_prefix else note == ""


@pytest.mark.asyncio
async def test_hardcoded_default_project_is_refilled(monkeypatch):
    """写死的兜底项目等同于「没有 project」，必须重新取上游项目。"""
    from src import auth

    fetch = AsyncMock(return_value=("real-project", "free-tier"))
    monkeypatch.setattr("src.google_oauth_api.fetch_project_id_and_tier", fetch)
    monkeypatch.setattr("config.get_antigravity_api_url", AsyncMock(return_value="http://agy.test"))
    monkeypatch.setattr(
        "src.storage_adapter.get_storage_adapter",
        AsyncMock(return_value=SimpleNamespace(compare_and_swap_credential=AsyncMock())),
    )
    data = {"access_token": "tok", "project_id": auth.DEFAULT_PROJECT_ID,
            "project_source": "default"}

    assert await backfill.resolve_project_id("F.json", data) == "real-project"
    assert data["project_id"] == "real-project"
    fetch.assert_awaited_once()
