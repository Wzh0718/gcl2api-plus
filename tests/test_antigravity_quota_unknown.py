"""额度缺字段语义：remainingFraction 缺失必须是“未知”，不能落成 0。

2026-12-11 生产实测：未验证/未授权账号的 fetchAvailableModels 返回 quotaInfo
只有 resetTime，没有 remainingFraction；此前默认 0 会让面板显示“已用尽”，
也会让避让逻辑误判额度耗尽。分组额度来自官方客户端才发的 retrieveUserQuotaSummary，
默认不再顺带请求。
"""

import pytest

from src.api import antigravity as ag


class _FakeResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code
        self.text = str(payload)

    def json(self):
        return self._payload


@pytest.mark.asyncio
async def test_missing_remaining_fraction_is_unknown(monkeypatch):
    payload = {
        "models": {
            "gemini-4-hydrogen-high": {
                "quotaInfo": {"resetTime": "2026-12-14T07:01:28Z"},
            },
            "gemini-4-carbon-high": {
                "quotaInfo": {"remainingFraction": 0.4, "resetTime": "2026-12-14T07:01:28Z"},
            },
        }
    }

    async def fake_post(path, headers, json_body=None, proxy_url=None, timeout=None):
        assert path == "/v1internal:fetchAvailableModels"
        return _FakeResponse(payload)

    async def boom_groups(*args, **kwargs):
        raise AssertionError("retrieveUserQuotaSummary 默认不应被调用")

    monkeypatch.setattr(ag, "_post_with_host_fallback", fake_post)
    monkeypatch.setattr(ag, "_fetch_quota_summary_groups", boom_groups)
    monkeypatch.delenv("ANTIGRAVITY_QUOTA_SUMMARY_ENABLED", raising=False)

    result = await ag.fetch_quota_info("token", project_id="proj", credential_data={})

    assert result["success"] is True
    unknown_model = result["models"]["gemini-4-hydrogen-high"]
    assert unknown_model["remaining"] is None
    assert unknown_model["unknown"] is True
    # resetTime 仍然保留，面板可以显示“下次重置”
    assert unknown_model["resetTime"] != "N/A"

    known_model = result["models"]["gemini-4-carbon-high"]
    assert known_model["remaining"] == 0.4
    assert known_model["unknown"] is False

    assert result["groups"] is None


@pytest.mark.asyncio
async def test_quota_summary_only_when_explicitly_enabled(monkeypatch):
    payload = {"models": {"m": {"quotaInfo": {"remainingFraction": 1.0}}}}
    called = []

    async def fake_post(path, headers, json_body=None, proxy_url=None, timeout=None):
        return _FakeResponse(payload)

    async def fake_groups(*args, **kwargs):
        called.append(True)
        return [{"displayName": "Gemini", "buckets": []}]

    monkeypatch.setattr(ag, "_post_with_host_fallback", fake_post)
    monkeypatch.setattr(ag, "_fetch_quota_summary_groups", fake_groups)
    monkeypatch.setenv("ANTIGRAVITY_QUOTA_SUMMARY_ENABLED", "1")

    result = await ag.fetch_quota_info("token", project_id="proj", credential_data={})

    assert called == [True]
    assert result["groups"] == [{"displayName": "Gemini", "buckets": []}]
