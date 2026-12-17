"""1.5.32 Gemini Teams / Business（BAIC）通道回归测试。"""

import json

import pytest

from src.antigravity_business import (
    ACCOUNT_TRACK_BUSINESS,
    ACCOUNT_TRACK_CONSUMER,
    antigravity_account_track,
    build_business_generate_payload,
    normalize_antigravity_credential,
)
from src.google_oauth_api import Credentials
from src.utils import (
    ANTIGRAVITY_AICODE_SCOPE,
    build_antigravity_user_agent,
)


BUSINESS_CREDENTIAL = {
    "auth_method": "gcp",
    "unified": True,
    "user_tier": "WS_GEMINI_TEAMS_STANDARD_TIER",
    "region": "global",
    "project_id": "acme-team-project",
    "oauth_client_key": "antigravity_unified",
    "token": "fake-token",
    "refresh_token": "fake-refresh",
}


class _FakeResponse:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload or {}
        self.text = text

    def json(self):
        return self._payload


def test_business_user_agent_matches_1_5_32_capture():
    ua = build_antigravity_user_agent(
        version="1.5.32",
        os_type="linux",
        arch="amd64",
        cl="1045645575",
        surface="tui",
        business=True,
    )
    assert ua == (
        "antigravity/cli/1.5.32 (aidev_client; os_type=linux; arch=amd64; "
        "cl=1045645575; auth_method=gcp; datacollection_opt_in=false; "
        "telemetry_force_disabled=true)"
    )


def test_account_track_detection():
    assert antigravity_account_track(BUSINESS_CREDENTIAL) == ACCOUNT_TRACK_BUSINESS
    assert antigravity_account_track(
        {"auth_method": "consumer", "user_tier": "consumer"}
    ) == ACCOUNT_TRACK_CONSUMER
    assert antigravity_account_track(
        {"paid_tier": {"id": "ws-gemini-teams-standard-tier"}}
    ) == ACCOUNT_TRACK_BUSINESS
    assert antigravity_account_track({"tier": "pro"}) == ACCOUNT_TRACK_CONSUMER


def test_normalize_official_unified_token_file():
    raw = {
        "token": {
            "access_token": "access-1",
            "refresh_token": "refresh-1",
            "expiry": "2026-12-17T17:43:14.052848744+08:00",
        },
        "auth_method": "gcp",
        "unified": True,
        "id_token_email": "member@acme.example",
        "project_id": "acme-team-project",
        "region": "global",
        "user_tier": "WS_GEMINI_TEAMS_STANDARD_TIER",
        "license_type": 2,
        "organization_name": "Acme",
    }
    out = normalize_antigravity_credential(raw)
    assert out["token"] == "access-1"
    assert out["access_token"] == "access-1"
    assert out["refresh_token"] == "refresh-1"
    assert out["expiry"].startswith("2026-12-17T17:43:14")
    assert out["user_email"] == "member@acme.example"
    assert out["oauth_client_key"] == "antigravity_unified"
    assert out["user_tier"] == "WS_GEMINI_TEAMS_STANDARD_TIER"
    assert out["organization_name"] == "Acme"
    assert ANTIGRAVITY_AICODE_SCOPE in out["token_scopes"]


def test_normalize_consumer_unified_token_omits_aicode_scope():
    raw = {
        "token": {"access_token": "a", "refresh_token": "r"},
        "auth_method": "consumer",
        "unified": True,
        "tier_display_name": "ws-gemini-teams-standard-tier",
    }
    out = normalize_antigravity_credential(raw)
    assert out["oauth_client_key"] == "antigravity_unified"
    assert ANTIGRAVITY_AICODE_SCOPE not in out["token_scopes"]


def test_legacy_flat_credential_is_not_rewritten():
    raw = {
        "client_id": "old-client",
        "client_secret": "old-secret",
        "token": "legacy-access",
        "refresh_token": "legacy-refresh",
        "project_id": "legacy-project",
    }
    assert normalize_antigravity_credential(raw) == raw


def test_credentials_from_dict_derives_unified_business_scopes():
    creds = Credentials.from_dict(dict(BUSINESS_CREDENTIAL))
    assert ANTIGRAVITY_AICODE_SCOPE in creds.scopes
    assert "https://www.googleapis.com/auth/cloud-platform" in creds.scopes

    legacy = Credentials.from_dict({
        "token": "t", "refresh_token": "r", "client_id": "c", "client_secret": "s",
    })
    assert legacy.scopes == []


@pytest.mark.asyncio
async def test_unified_refresh_sends_scope_parameter(monkeypatch):
    from src import google_oauth_api as oauth

    captured = {}

    async def fake_post_async(url, data=None, **kwargs):
        captured.update(data or {})
        return _FakeResponse(200, {"access_token": "new-token", "expires_in": 3600})

    monkeypatch.setattr(oauth, "post_async", fake_post_async)
    creds = Credentials(
        access_token="old-token",
        refresh_token="refresh-1",
        oauth_client_key="antigravity_unified",
        scopes=[
            "https://www.googleapis.com/auth/cloud-platform",
            ANTIGRAVITY_AICODE_SCOPE,
        ],
    )
    await creds.refresh()
    assert creds.access_token == "new-token"
    assert captured["grant_type"] == "refresh_token"
    assert ANTIGRAVITY_AICODE_SCOPE in captured["scope"]


def test_build_business_generate_payload_strips_client_session_fields():
    inner = {
        "contents": [{"role": "user", "parts": [{"text": "hi"}]}],
        "systemInstruction": {"parts": [{"text": "sys"}]},
        "generationConfig": {"maxOutputTokens": 128},
        "labels": {"model_enum": "MODEL_PLACEHOLDER_M1"},
        "sessionId": "-123",
        "metadata": {"ideType": "JETSKI"},
        "requestId": "agent/1",
    }
    payload = build_business_generate_payload(
        inner, "gemini-4-hydrogen-low", BUSINESS_CREDENTIAL
    )
    assert payload["model"] == "gemini-4-hydrogen-low"
    assert payload["contents"] == inner["contents"]
    assert payload["systemInstruction"] == inner["systemInstruction"]
    assert payload["generationConfig"] == inner["generationConfig"]
    assert "sessionId" not in payload
    assert "metadata" not in payload
    assert "requestId" not in payload
    assert payload["entitlement"] == {
        "userTier": "WS_GEMINI_TEAMS_STANDARD_TIER",
        "licenseLocation": "global",
    }


def test_build_antigravity_headers_account_track_and_ua(monkeypatch):
    from src.api.antigravity import build_antigravity_headers

    monkeypatch.setenv("ANTIGRAVITY_CHANNEL", "cli")
    consumer_headers = build_antigravity_headers(
        "tok",
        credential_data={"auth_method": "consumer"},
        credential_name="consumer.json",
    )
    assert consumer_headers["X-Aicode-Account-Track"] == "consumer"
    assert "auth_method=consumer" in consumer_headers["User-Agent"]
    assert "telemetry_force_disabled" not in consumer_headers["User-Agent"]

    business_headers = build_antigravity_headers(
        "tok", credential_data=BUSINESS_CREDENTIAL, credential_name="business.json"
    )
    assert business_headers["X-Aicode-Account-Track"] == "business"
    assert "auth_method=gcp" in business_headers["User-Agent"]
    assert "telemetry_force_disabled=true" in business_headers["User-Agent"]


@pytest.mark.asyncio
async def test_build_generation_target_business_url_and_envelope(monkeypatch):
    from src.api import antigravity as ag

    async def fake_base_url():
        return "https://businessaicode.googleapis.com"

    async def fake_wrap(inner, model, project_id, **kwargs):
        return (
            {
                "request": {
                    "contents": inner.get("contents"),
                    "sessionId": "-1",
                    "generationConfig": {"maxOutputTokens": 64},
                },
                "requestId": "agent/req-1",
            },
            "agent/req-1",
        )

    monkeypatch.setattr(ag, "get_antigravity_business_api_url", fake_base_url)
    monkeypatch.setattr(ag, "wrap_cli_request", fake_wrap)

    url, headers, payload, request_id = await ag._build_generation_target(
        inner_request={"contents": [{"role": "user", "parts": [{"text": "hi"}]}]},
        model_name="gemini-4-hydrogen-low",
        project_id="acme-team-project",
        access_token="tok",
        credential_data=BUSINESS_CREDENTIAL,
        credential_key="business.json",
        stream=True,
    )
    assert url == (
        "https://businessaicode.googleapis.com/v1beta/projects/acme-team-project"
        "/locations/global:streamGenerateContent?alt=sse"
    )
    assert headers["X-Aicode-Account-Track"] == "business"
    assert headers["X-Goog-User-Project"] == "acme-team-project"
    assert headers["X-Aicode-Request-Id"] == "agent/req-1"
    assert payload["model"] == "gemini-4-hydrogen-low"
    assert payload["entitlement"]["userTier"] == "WS_GEMINI_TEAMS_STANDARD_TIER"
    assert "sessionId" not in payload
    assert request_id == "agent/req-1"


@pytest.mark.asyncio
async def test_business_quota_uses_baic_fetch_quota_status(monkeypatch):
    from src.api import antigravity as ag

    captured = {}

    async def fake_base_url():
        return "https://businessaicode.googleapis.com"

    async def fake_get_async(url, headers=None, timeout=None, **kwargs):
        captured["url"] = url
        captured["headers"] = headers
        return _FakeResponse(200, {"groups": [{"displayName": "Teams", "buckets": []}]})

    monkeypatch.setattr(ag, "get_antigravity_business_api_url", fake_base_url)
    monkeypatch.setattr(ag, "get_async", fake_get_async)

    result = await ag.fetch_quota_info(
        "tok",
        project_id="acme-team-project",
        credential_data=BUSINESS_CREDENTIAL,
        credential_name="business.json",
    )
    assert result["success"] is True
    assert result["groups"] == [{"displayName": "Teams", "buckets": []}]
    assert captured["url"] == (
        "https://businessaicode.googleapis.com/v1beta/projects/acme-team-project"
        "/locations/global:fetchQuotaStatus?entitlement.userTier="
        "WS_GEMINI_TEAMS_STANDARD_TIER"
    )
    assert captured["headers"]["X-Aicode-Account-Track"] == "business"
    assert captured["headers"]["X-Goog-User-Project"] == "acme-team-project"


@pytest.mark.asyncio
async def test_business_fetch_available_models_skips_consumer_endpoint(monkeypatch):
    from src.api import antigravity as ag

    async def fake_get_valid_credential(**_kwargs):
        return "business.json", dict(BUSINESS_CREDENTIAL)

    async def boom(*_args, **_kwargs):
        raise AssertionError("business model listing must not hit consumer endpoint")

    monkeypatch.setattr(
        ag.credential_manager, "get_valid_credential", fake_get_valid_credential
    )
    monkeypatch.setattr(ag, "_post_with_host_fallback", boom)
    models = await ag.fetch_available_models()
    assert models
    assert all(item["object"] == "model" for item in models)

