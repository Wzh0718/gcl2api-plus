"""换号候选的养号预检与未发送原因摘要。

对应 2026-12-02 生产：gemini-2.5-flash-lite 上游 503 后，换号选中一个
小时预算已满的 warming 号，准入被拒却不再换下一个，最终把 503 透传给
客户端，面板显示「503 → 未发送」。
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.api import text_retry
from src.api.text_retry_trace import TextRetryTrace


class _FakeManager:
    def __init__(self, candidates):
        self.candidates = candidates

    async def get_valid_credential(self, *, mode, model_name, exclude_filenames):
        for name, data in self.candidates:
            if name not in exclude_filenames:
                return name, dict(data)
        return None


def _response(status: int) -> SimpleNamespace:
    return SimpleNamespace(status_code=status, headers={}, rate_limit=None)


@pytest.mark.asyncio
async def test_alternate_account_skips_warmup_blocked_candidate(monkeypatch):
    """候选预算满时跳过并继续找下一个，而不是选中后再被准入拒绝。"""

    async def reject(name, mode):
        return "hourly_cap" if name == "b.json" else ""

    monkeypatch.setattr(text_retry, "_warmup_reject_reason", reject)
    out: dict[str, str] = {}
    got = await text_retry.alternate_account(
        _FakeManager([("b.json", {"user_email": "b@x"}), ("c.json", {"user_email": "c@x"})]),
        "antigravity",
        "gemini-2.5-flash-lite",
        "a.json",
        {"user_email": "a@x"},
        0,
        reason_out=out,
    )

    assert got is not None and got[0] == "c.json"
    assert out["reason"] == "hourly_cap"


@pytest.mark.asyncio
async def test_alternate_account_reports_reason_when_all_candidates_blocked(monkeypatch):
    """全池都不可发送时返回 None，并把跳过原因交给调用方展示。"""

    async def reject(name, mode):
        return "hourly_cap"

    monkeypatch.setattr(text_retry, "_warmup_reject_reason", reject)
    out: dict[str, str] = {}
    got = await text_retry.alternate_account(
        _FakeManager([("b.json", {"user_email": "b@x"})]),
        "antigravity",
        "m",
        "a.json",
        {"user_email": "a@x"},
        0,
        reason_out=out,
    )

    assert got is None
    assert out["reason"] == "hourly_cap"


@pytest.mark.asyncio
async def test_alternate_account_scan_is_bounded(monkeypatch):
    """候选池异常时不无限扫描。"""
    monkeypatch.setattr(text_retry, "_warmup_reject_reason", AsyncMock(return_value="hourly_cap"))
    candidates = [(f"n{i}.json", {"access_token": f"t{i}"}) for i in range(20)]
    got = await text_retry.alternate_account(
        _FakeManager(candidates),
        "antigravity",
        "m",
        "cur.json",
        {"access_token": "cur"},
        0,
    )
    assert got is None


def test_trace_records_not_sent_reason():
    """未发送的候选要带原因，面板才能解释「为什么没发」。"""
    trace = TextRetryTrace("a.json", "m", _response(503), 1.2)
    trace.selected("b.json", "m", reason="hourly_cap")
    snapshot = trace.snapshot()
    assert snapshot["state"] == "not_sent"
    assert snapshot["attempts"][1]["reason"] == "hourly_cap"

    trace.not_sent_reason("no_project")
    assert trace.snapshot()["attempts"][1]["reason"] == "no_project"


def test_trace_records_no_candidate_reason():
    """无备选账号时把扫描跳过原因写进摘要顶层。"""
    trace = TextRetryTrace("a.json", "m", _response(503), 0.5)
    trace.selected(None, "m", reason="hourly_cap")
    snapshot = trace.snapshot()
    assert snapshot["state"] == "no_candidate"
    assert snapshot["reason"] == "hourly_cap"
