import asyncio
import time
from unittest.mock import AsyncMock, patch

import pytest


class FakeResponse:
    def __init__(self, status_code, payload=None):
        self.status_code = status_code
        self._payload = payload or {}
        self.content = b"{}"
        self.headers = {}
        self.text = str(self._payload)

    def json(self):
        return self._payload


@pytest.mark.asyncio
async def test_image_wrapper_uses_image_generation_credit_contract():
    from src.api import antigravity

    state = antigravity.AntigravitySessionState(
        conversation_id="conv",
        trajectory_id="traj",
        session_id="sess",
        step_index=0,
        created_at=0.0,
        last_used_at=0.0,
    )
    with patch.object(antigravity, "_get_session_state", AsyncMock(return_value=state)):
        payload, _ = await antigravity.wrap_cli_request(
            {
                "contents": [{"role": "user", "parts": [{"text": "draw"}]}],
                "generationConfig": {"responseModalities": ["IMAGE"]},
            },
            "gemini-3.1-flash-image",
            "project-1",
            user_email="image@example.com",
        )

    assert payload["requestType"] == "image_gen"
    assert "enabledCreditTypes" not in payload
    assert "sessionId" not in payload["request"]
    assert "labels" not in payload["request"]
    assert "toolConfig" not in payload["request"]
    # agy hub 2.31.0 原生图片信封（实测）：requestId 前缀 image_gen，
    # request 内无 model / responseModalities。
    assert payload["requestId"].startswith("image_gen/")
    assert "model" not in payload["request"]
    assert "responseModalities" not in payload["request"]["generationConfig"]


def test_image_headers_match_native_cli_without_quota_project_headers():
    from src.api import antigravity
    from src.utils import get_antigravity_user_agent

    headers = antigravity.build_antigravity_headers(
        "redacted",
        image_request=True,
        project_id="project-1",
    )

    assert headers == {
        "User-Agent": get_antigravity_user_agent(),
        "Authorization": "Bearer redacted",
        "Content-Type": "application/json",
        "Accept-Encoding": "gzip",
        "X-Aicode-Account-Track": "consumer",
    }


@pytest.mark.asyncio
async def test_agent_wrapper_matches_hub_envelope():
    from src.api import antigravity

    state = antigravity.AntigravitySessionState(
        conversation_id="conv",
        trajectory_id="traj",
        session_id="sess",
        step_index=0,
        created_at=0.0,
        last_used_at=0.0,
    )
    with patch.object(antigravity, "_get_session_state", AsyncMock(return_value=state)):
        payload, _ = await antigravity.wrap_cli_request(
            {"contents": [{"role": "user", "parts": [{"text": "hello"}]}]},
            "gemini-3.8-flash-high",
            "project-1",
            user_email="agent@example.com",
        )

    assert payload["requestType"] == "agent"
    assert "enabledCreditTypes" not in payload
    assert "toolConfig" not in payload["request"]
    labels = payload["request"]["labels"]
    # 2026-12-01 对 agy CLI 1.5.20 的 mitm 实抓：9 个业务键 + trajectory_source。
    assert set(labels.keys()) == {
        "cascade_id", "root_cascade_id", "request_id", "trajectory_id",
        "trajectory_source", "last_step_index", "model_enum",
        "used_claude", "used_claude_conservative", "used_non_gemini_model",
    }
    assert labels["trajectory_source"] == "CORTEX_TRAJECTORY_SOURCE_CLI"
    assert labels["root_cascade_id"] == "conv"
    assert labels["cascade_id"] == "conv"
    assert labels["request_id"] == "traj-0"
    assert labels["model_enum"] == "MODEL_PLACEHOLDER_M318"
    gen_cfg = payload["request"]["generationConfig"]
    assert gen_cfg["maxOutputTokens"] == 65536
    assert gen_cfg["thinkingConfig"] == {
        "includeThoughts": True,
        "thinkingBudget": -1,
    }


@pytest.mark.asyncio
async def test_agent_wrapper_rejects_unknown_model_enum():
    from src.api import antigravity

    with pytest.raises(ValueError, match="model enum"):
        await antigravity.wrap_cli_request(
            {"contents": [{"role": "user", "parts": [{"text": "hello"}]}]},
            "gemini-unregistered-model",
            "project-1",
        )


@pytest.mark.asyncio
async def test_agent_wrapper_refreshes_unknown_model_catalog_for_credential():
    from src.api import antigravity
    from src.antigravity_model_catalog import update_from_catalog

    state = antigravity.AntigravitySessionState(
        conversation_id="conv",
        trajectory_id="traj",
        session_id="sess",
        step_index=0,
        created_at=0.0,
        last_used_at=0.0,
    )

    async def fetch_models(**kwargs):
        assert kwargs["credential_name"] == "account.json"
        assert kwargs["credential_data"]["access_token"] == "token"
        update_from_catalog({
            "gemini-directory-only-model": {
                "model": "MODEL_PLACEHOLDER_M999",
                "supportsThinking": True,
                "thinkingBudget": -1,
                "maxOutputTokens": 65536,
            }
        })
        return {"gemini-directory-only-model"}

    with (
        patch.object(antigravity, "_get_session_state", AsyncMock(return_value=state)),
        patch.object(
            antigravity, "_get_available_models_for_credential", side_effect=fetch_models
        ),
    ):
        payload, _ = await antigravity.wrap_cli_request(
            {"contents": [{"role": "user", "parts": [{"text": "hello"}]}]},
            "gemini-directory-only-model",
            "project-1",
            credential_key="account.json",
            credential_data={"access_token": "token"},
        )

    assert payload["request"]["labels"]["model_enum"] == "MODEL_PLACEHOLDER_M999"
    assert payload["request"]["generationConfig"]["thinkingConfig"]["thinkingBudget"] == -1


@pytest.mark.asyncio
async def test_session_cache_is_isolated_by_credential():
    from src.api import antigravity

    antigravity._session_states.clear()
    request = {"sessionId": "explicit-conversation", "contents": [{"role": "user", "parts": [{"text": "same conversation"}]}]}
    with patch.object(antigravity, "_get_redis", AsyncMock(return_value=None)):
        account_a = await antigravity._get_session_state(request, "gemini-test", "a.json")
        account_a_first_step = account_a.step_index
        account_a_session_id = account_a.session_id
        account_b = await antigravity._get_session_state(request, "gemini-test", "b.json")
        account_b_first_step = account_b.step_index
        account_b_session_id = account_b.session_id
        account_a_again = await antigravity._get_session_state(request, "gemini-test", "a.json")

    assert account_b_session_id != account_a_session_id
    assert account_b_first_step == 1
    assert account_a_again.step_index == account_a_first_step + 1
    assert account_a_again.session_id == account_a_session_id


@pytest.mark.asyncio
async def test_redis_session_keys_are_isolated_by_credential():
    from src.api import antigravity

    class FakeRedis:
        def __init__(self):
            self.values = {}

        async def eval(self, script, numkeys, key, initial, now, ttl, max_steps):
            import json
            state = json.loads(self.values.get(key, initial))
            if key in self.values:
                state["step_index"] += 1
                state["last_used_at"] = float(now)
            self.values[key] = json.dumps(state)
            return self.values[key]

    redis = FakeRedis()
    request = {"sessionId": "explicit-conversation", "contents": [{"role": "user", "parts": [{"text": "same conversation"}]}]}
    with patch.object(antigravity, "_get_redis", AsyncMock(return_value=redis)):
        account_a = await antigravity._get_session_state(request, "gemini-test", "a.json")
        account_b = await antigravity._get_session_state(request, "gemini-test", "b.json")
        account_a_again = await antigravity._get_session_state(request, "gemini-test", "a.json")

    assert len(redis.values) == 2
    assert account_b.session_id != account_a.session_id
    assert account_b.step_index == 1
    assert account_a_again.step_index == 2


def test_dynamic_image_model_candidates_stay_in_requested_tier():
    from src.api.antigravity import build_dynamic_image_model_candidates

    assert build_dynamic_image_model_candidates("gemini-3.1-flash-image") == [
        "gemini-3.1-flash-image",
        "gemini-3-flash-image",
    ]
    assert build_dynamic_image_model_candidates("gemini-3-pro-image") == [
        "gemini-3-pro-image",
        "gemini-3.1-pro-image",
    ]
    assert "gemini-3.1-flash-image" not in build_dynamic_image_model_candidates(
        "gemini-3-pro-image"
    )


@pytest.mark.asyncio
async def test_dynamic_image_model_uses_account_available_same_tier_alias(monkeypatch):
    from src.api import antigravity

    async def fake_available_models(**kwargs):
        return {"gemini-3-flash-image", "gemini-3.1-pro-image"}

    monkeypatch.setattr(antigravity, "_get_available_models_for_credential", fake_available_models)

    resolved = await antigravity.resolve_dynamic_image_model_for_credential(
        credential_name="ultra.json",
        credential_data={"access_token": "token", "project_id": "project"},
        requested_model="gemini-3.1-flash-image",
    )

    assert resolved == "gemini-3-flash-image"


@pytest.mark.asyncio
async def test_dynamic_image_model_cache_prunes_expired_entries_and_stays_bounded(
    monkeypatch,
):
    from src.api import antigravity

    now = time.monotonic()
    antigravity._image_available_models_cache.clear()
    antigravity._image_available_models_cache.update(
        {
            f"expired-{index}:project": (
                now - antigravity.IMAGE_MODEL_CACHE_TTL_SECONDS - 1,
                {"gemini-3.1-flash-image"},
            )
            for index in range(antigravity.MAX_IMAGE_MODEL_CACHE_ENTRIES + 1)
        }
    )

    upstream = AsyncMock(
        return_value=FakeResponse(
            200,
            {
                "models": {
                    "gemini-3.1-flash-image": {},
                }
            },
        )
    )
    monkeypatch.setattr(antigravity, "post_async", upstream)
    monkeypatch.setattr(
        antigravity,
        "get_antigravity_api_url",
        lambda: async_value("https://daily-cloudcode-pa.googleapis.com"),
    )

    available = await antigravity._get_available_models_for_credential(
        credential_name="current.json",
        credential_data={
            "access_token": "redacted",
            "project_id": "current-project",
        },
    )

    assert available == {"gemini-3.1-flash-image"}
    assert len(antigravity._image_available_models_cache) <= (
        antigravity.MAX_IMAGE_MODEL_CACHE_ENTRIES
    )
    assert all(
        not cache_key.startswith("expired-")
        for cache_key in antigravity._image_available_models_cache
    )
    assert upstream.await_args.kwargs["url"] == (
        "https://daily-cloudcode-pa.googleapis.com/v1internal:fetchAvailableModels"
    )


@pytest.mark.asyncio
async def test_dynamic_image_model_lookup_stops_after_project_403(
    monkeypatch,
):
    from src.api import antigravity

    antigravity._image_available_models_cache.clear()
    upstream = AsyncMock(
        return_value=FakeResponse(403, {"error": {"message": "project rejected"}})
    )
    monkeypatch.setattr(antigravity, "post_async", upstream)
    monkeypatch.setattr(
        antigravity,
        "get_antigravity_api_url",
        lambda: async_value("https://daily-cloudcode-pa.googleapis.com"),
    )

    available = await antigravity._get_available_models_for_credential(
        credential_name="ultra.json",
        credential_data={
            "access_token": "redacted",
            "project_id": "project-1",
        },
    )

    assert available == set()
    upstream.assert_awaited_once()
    call = upstream.await_args.kwargs
    assert call["url"] == (
        "https://daily-cloudcode-pa.googleapis.com/v1internal:fetchAvailableModels"
    )
    assert call["json"] == {"project": "project-1"}
    assert "x-goog-user-project" not in call["headers"]


def test_image_account_priority_uses_rotation_before_usage_and_tier():
    from src.credential_manager import rank_antigravity_image_candidates

    now = time.time()
    ranked = rank_antigravity_image_candidates(
        {
            "pro.json": {
                "disabled": False,
                "tier": "pro",
                "call_count": 0,
                "rotation_order": 1,
                "last_success": now,
                "model_cooldowns": {},
            },
            "ultra.json": {
                "disabled": False,
                "tier": "ultra",
                "call_count": 4,
                "rotation_order": 0,
                "last_success": now - 100,
                "model_cooldowns": {},
            },
        },
        model_name="gemini-3.1-flash-image",
        runtime_health={},
        now=now,
    )

    assert ranked == ["ultra.json", "pro.json"]


def test_image_account_priority_uses_rotation_when_usage_is_equal():
    from src.credential_manager import rank_antigravity_image_candidates

    ranked = rank_antigravity_image_candidates(
        {
            "pro.json": {
                "disabled": False,
                "tier": "pro",
                "call_count": 3,
                "rotation_order": 0,
                "model_cooldowns": {},
            },
            "ultra.json": {
                "disabled": False,
                "tier": "ultra",
                "call_count": 3,
                "rotation_order": 1,
                "model_cooldowns": {},
            },
        },
        model_name="gemini-3.1-flash-image",
    )

    assert ranked == ["pro.json", "ultra.json"]


def test_recent_image_success_does_not_create_sticky_routing():
    from src.credential_manager import rank_antigravity_image_candidates

    now = time.time()
    ranked = rank_antigravity_image_candidates(
        {
            "recent.json": {
                "disabled": False,
                "tier": "pro",
                "call_count": 8,
                "rotation_order": 0,
                "model_cooldowns": {},
            },
            "underused.json": {
                "disabled": False,
                "tier": "pro",
                "call_count": 2,
                "rotation_order": 1,
                "model_cooldowns": {},
            },
        },
        model_name="gemini-3.1-flash-image",
        runtime_health={"recent.json": {"last_success_at": now - 1}},
        now=now,
    )

    assert ranked == ["recent.json", "underused.json"]


def test_recent_ultra_capacity_failure_temporarily_promotes_pro():
    from src.credential_manager import rank_antigravity_image_candidates

    now = time.time()
    ranked = rank_antigravity_image_candidates(
        {
            "pro.json": {
                "disabled": False,
                "tier": "pro",
                "last_success": now - 200,
                "model_cooldowns": {},
            },
            "ultra.json": {
                "disabled": False,
                "tier": "utrl",
                "last_success": now - 100,
                "model_cooldowns": {},
            },
        },
        model_name="gemini-3.1-flash-image",
        runtime_health={
            "ultra.json": {
                "last_capacity_failure_at": now - 5,
                "last_success_at": 0,
            }
        },
        now=now,
    )

    assert ranked == ["pro.json", "ultra.json"]


@pytest.mark.asyncio
async def test_image_generate_uses_configured_daily_host_without_host_fallback(
    monkeypatch,
):
    from src.api import antigravity

    calls = []

    async def fake_post(**kwargs):
        calls.append(kwargs["url"])
        return FakeResponse(503, {"error": "capacity unavailable"})

    monkeypatch.setattr(antigravity, "post_async", fake_post)
    monkeypatch.setattr(
        antigravity,
        "get_antigravity_api_url",
        lambda: async_value("https://daily-cloudcode-pa.googleapis.com"),
    )

    result = await antigravity._post_image_generate(
        headers={"Authorization": "Bearer redacted"},
        json_body={"requestType": "image_gen"},
        proxy_url=None,
    )

    assert result.response.status_code == 503
    assert result.host == "https://daily-cloudcode-pa.googleapis.com"
    assert len(result.attempts) == 1
    assert calls == [
        "https://daily-cloudcode-pa.googleapis.com/v1internal:generateContent",
    ]


@pytest.mark.asyncio
async def test_image_generate_respects_custom_target_route_for_account_429(
    monkeypatch,
):
    from src.api import antigravity

    calls = []

    async def fake_post(**kwargs):
        calls.append(kwargs["url"])
        return FakeResponse(429, {"error": "quota"})

    monkeypatch.setattr(antigravity, "post_async", fake_post)
    monkeypatch.setattr(
        antigravity,
        "get_antigravity_api_url",
        lambda: async_value("https://antigravity.invalid/base"),
    )

    result = await antigravity._post_image_generate(
        headers={"Authorization": "Bearer redacted"},
        json_body={"requestType": "image_gen"},
        proxy_url=None,
    )

    assert result.response.status_code == 429
    assert calls == [
        "https://antigravity.invalid/base/v1internal:generateContent",
    ]


@pytest.mark.asyncio
async def test_image_generate_returns_project_403_without_header_retry(monkeypatch):
    from src.api import antigravity

    sent_headers = []

    async def fake_post(**kwargs):
        sent_headers.append(dict(kwargs["headers"]))
        return FakeResponse(403)

    monkeypatch.setattr(antigravity, "post_async", fake_post)
    monkeypatch.setattr(
        antigravity,
        "get_antigravity_api_url",
        lambda: async_value("https://daily-cloudcode-pa.googleapis.com"),
    )

    result = await antigravity._post_image_generate(
        headers={"Authorization": "Bearer redacted"},
        json_body={"requestType": "image_gen"},
        proxy_url=None,
    )

    assert result.response.status_code == 403
    assert len(result.attempts) == 1
    assert sent_headers == [
        {"Authorization": "Bearer redacted"}
    ]


@pytest.mark.asyncio
async def test_image_generate_retries_capacity_using_upstream_retry_info(monkeypatch):
    from src.api import antigravity

    responses = [
        FakeResponse(
            503,
            {
                "error": {
                    "details": [
                        {
                            "@type": "type.googleapis.com/google.rpc.RetryInfo",
                            "retryDelay": "2s",
                        },
                        {"reason": "MODEL_CAPACITY_EXHAUSTED"},
                    ]
                }
            },
        ),
        FakeResponse(200, {"response": {"candidates": []}}),
    ]
    upstream = AsyncMock(side_effect=responses)
    sleep = AsyncMock()
    monkeypatch.setattr(antigravity, "post_async", upstream)
    monkeypatch.setattr(antigravity.asyncio, "sleep", sleep)
    monkeypatch.setattr(
        antigravity,
        "get_antigravity_api_url",
        lambda: async_value("https://daily-cloudcode-pa.googleapis.com"),
    )

    result = await antigravity._post_image_generate(
        headers={"Authorization": "Bearer redacted"},
        json_body={"requestType": "image_gen"},
        proxy_url=None,
    )

    assert result.response.status_code == 200
    assert len(result.attempts) == 2
    assert upstream.await_count == 2
    sleep.assert_awaited_once_with(2.0)


@pytest.mark.asyncio
async def test_image_credential_selection_uses_rotation_and_exclusions(monkeypatch):
    from src.credential_manager import CredentialManager

    class FakeAdapter:
        async def health_ready_credential_names(self, policy):
            return set(await self.get_all_credential_states("antigravity"))

        async def get_all_credential_states(self, mode):
            assert mode == "antigravity"
            return {
                "pro.json": {
                    "disabled": False,
                    "tier": "pro",
                    "last_success": 20,
                    "model_cooldowns": {},
                    "user_email": "pro@example.com",
                },
                "ultra.json": {
                    "disabled": False,
                    "tier": "ultra",
                    "last_success": 10,
                    "model_cooldowns": {},
                    "user_email": "ultra@example.com",
                },
            }

        async def get_credential(self, filename, mode):
            return {
                "access_token": f"token-{filename}",
                "project_id": f"project-{filename}",
                "expiry": "2999-01-01T00:00:00+00:00",
            }

        async def resolve_credential_network(self, filename, mode):
            return {"proxy_mode": "direct", "proxy_url": None}

    manager = CredentialManager()
    manager._initialized = True
    manager._storage_adapter = FakeAdapter()
    monkeypatch.setattr(
        manager,
        "ensure_antigravity_account_ready",
        lambda filename, data: async_value(data),
    )

    first = await manager.get_valid_credential(
        mode="antigravity", model_name="gemini-3.1-flash-image"
    )
    second = await manager.get_valid_credential(
        mode="antigravity",
        model_name="gemini-3.1-flash-image",
        exclude_filenames={"pro.json"},
    )

    assert first[0] == "pro.json"
    assert first[1]["tier"] == "pro"
    assert second[0] == "ultra.json"


@pytest.mark.asyncio
async def test_image_selection_advances_usage_before_reusing_account(monkeypatch):
    from src.credential_manager import CredentialManager

    class FakeAdapter:
        async def health_ready_credential_names(self, policy):
            return set(await self.get_all_credential_states("antigravity"))

        def __init__(self):
            self.states = {
                "first.json": {
                    "disabled": False,
                    "tier": "pro",
                    "call_count": 0,
                    "rotation_order": 0,
                    "model_cooldowns": {},
                },
                "second.json": {
                    "disabled": False,
                    "tier": "pro",
                    "call_count": 0,
                    "rotation_order": 1,
                    "model_cooldowns": {},
                },
            }

        async def get_all_credential_states(self, mode):
            return {name: dict(state) for name, state in self.states.items()}

        async def mark_credential_selected(
            self, filename, *, mode, expected_call_count
        ):
            state = self.states[filename]
            if state["call_count"] != expected_call_count:
                return False
            state["call_count"] += 1
            state["routing_turn"] = max(
                item.get("routing_turn", 0) for item in self.states.values()
            ) + 1
            return True

        async def get_credential(self, filename, mode):
            return {
                "access_token": f"token-{filename}",
                "project_id": f"project-{filename}",
                "expiry": "2999-01-01T00:00:00+00:00",
            }

        async def resolve_credential_network(self, filename, mode):
            return {"proxy_mode": "direct", "proxy_url": None}

    manager = CredentialManager()
    manager._initialized = True
    manager._storage_adapter = FakeAdapter()
    monkeypatch.setattr(
        manager,
        "ensure_antigravity_account_ready",
        lambda filename, data: async_value(data),
    )

    first = await manager.get_valid_credential(
        mode="antigravity", model_name="gemini-3.1-flash-image"
    )
    await manager.release_image_credential(
        first[0], first[1]["_image_lease_id"]
    )
    second = await manager.get_valid_credential(
        mode="antigravity", model_name="gemini-3.1-flash-image"
    )

    assert first[0] == "first.json"
    assert second[0] == "second.json"
    assert manager._storage_adapter.states["first.json"]["call_count"] == 1
    assert manager._storage_adapter.states["second.json"]["call_count"] == 1
    await manager.release_image_credential(
        second[0], second[1]["_image_lease_id"]
    )


@pytest.mark.asyncio
async def test_image_selection_refreshes_after_cross_worker_claim_conflict(
    monkeypatch,
):
    from src.credential_manager import CredentialManager

    class FakeAdapter:
        async def health_ready_credential_names(self, policy):
            return set(await self.get_all_credential_states("antigravity"))

        def __init__(self):
            self.states = {
                "contended.json": {
                    "disabled": False,
                    "tier": "pro",
                    "call_count": 0,
                    "rotation_order": 0,
                    "model_cooldowns": {},
                },
                "available.json": {
                    "disabled": False,
                    "tier": "pro",
                    "call_count": 0,
                    "rotation_order": 1,
                    "model_cooldowns": {},
                },
            }

        async def get_all_credential_states(self, mode):
            return {name: dict(state) for name, state in self.states.items()}

        async def mark_credential_selected(
            self, filename, *, mode, expected_call_count
        ):
            state = self.states[filename]
            if filename == "contended.json" and state["call_count"] == 0:
                state["call_count"] = 1
                state["routing_turn"] = 1
                return False
            if state["call_count"] != expected_call_count:
                return False
            state["call_count"] += 1
            state["routing_turn"] = max(
                item.get("routing_turn", 0) for item in self.states.values()
            ) + 1
            return True

        async def get_credential(self, filename, mode):
            return {
                "access_token": f"token-{filename}",
                "project_id": f"project-{filename}",
                "expiry": "2999-01-01T00:00:00+00:00",
            }

        async def resolve_credential_network(self, filename, mode):
            return {"proxy_mode": "direct", "proxy_url": None}

    manager = CredentialManager()
    manager._initialized = True
    manager._storage_adapter = FakeAdapter()
    monkeypatch.setattr(
        manager,
        "ensure_antigravity_account_ready",
        lambda filename, data: async_value(data),
    )

    selected = await manager.get_valid_credential(
        mode="antigravity", model_name="gemini-3.1-flash-image"
    )

    assert selected[0] == "available.json"
    await manager.release_image_credential(
        selected[0], selected[1]["_image_lease_id"]
    )


@pytest.mark.asyncio
async def test_explicit_image_request_uses_image_pool_for_non_image_model_alias(
    monkeypatch,
):
    from src.credential_manager import CredentialManager

    class FakeAdapter:
        async def health_ready_credential_names(self, policy):
            return set(await self.get_all_credential_states("antigravity"))

        async def get_all_credential_states(self, mode):
            return {
                "ultra.json": {
                    "disabled": False,
                    "tier": "ultra",
                    "model_cooldowns": {},
                }
            }

        async def get_credential(self, filename, mode):
            return {
                "access_token": "token",
                "project_id": "project",
                "expiry": "2999-01-01T00:00:00+00:00",
            }

        async def resolve_credential_network(self, filename, mode):
            return {"proxy_mode": "direct", "proxy_url": None}

    manager = CredentialManager()
    manager._initialized = True
    manager._storage_adapter = FakeAdapter()
    monkeypatch.setattr(
        manager,
        "ensure_antigravity_account_ready",
        lambda filename, data: async_value(data),
    )

    selected = await manager.get_valid_credential(
        mode="antigravity",
        model_name="gemini-3.1-flash",
        image_request=True,
    )

    assert selected[0] == "ultra.json"
    assert selected[1]["_image_lease_id"]
    await manager.release_image_credential(
        selected[0], selected[1]["_image_lease_id"]
    )


@pytest.mark.asyncio
async def test_image_credential_selection_reserves_distinct_accounts_until_release(
    monkeypatch,
):
    from src.credential_manager import CredentialManager

    class FakeAdapter:
        async def health_ready_credential_names(self, policy):
            return set(await self.get_all_credential_states("antigravity"))

        async def get_all_credential_states(self, mode):
            return {
                "pro.json": {
                    "disabled": False,
                    "tier": "pro",
                    "model_cooldowns": {},
                },
                "ultra.json": {
                    "disabled": False,
                    "tier": "ultra",
                    "model_cooldowns": {},
                },
            }

        async def get_credential(self, filename, mode):
            return {
                "access_token": f"token-{filename}",
                "project_id": f"project-{filename}",
                "expiry": "2999-01-01T00:00:00+00:00",
            }

        async def resolve_credential_network(self, filename, mode):
            return {"proxy_mode": "direct", "proxy_url": None}

    manager = CredentialManager()
    manager._initialized = True
    manager._storage_adapter = FakeAdapter()
    monkeypatch.setattr(
        manager,
        "ensure_antigravity_account_ready",
        lambda filename, data: async_value(data),
    )

    first = await manager.get_valid_credential(
        mode="antigravity", model_name="gemini-3.1-flash-image"
    )
    second = await manager.get_valid_credential(
        mode="antigravity", model_name="gemini-3.1-flash-image"
    )

    assert {first[0], second[0]} == {"pro.json", "ultra.json"}

    waiting = asyncio.create_task(
        manager.get_valid_credential(
            mode="antigravity", model_name="gemini-3.1-flash-image"
        )
    )
    await asyncio.sleep(0)
    assert not waiting.done()

    released = await manager.release_image_credential(
        first[0], first[1]["_image_lease_id"]
    )
    assert released is True
    third = await asyncio.wait_for(waiting, timeout=1)
    assert third[0] == first[0]

    await manager.release_image_credential(
        second[0], second[1]["_image_lease_id"]
    )
    await manager.release_image_credential(
        third[0], third[1]["_image_lease_id"]
    )


@pytest.mark.asyncio
async def test_image_credential_release_is_token_safe_and_resettable(monkeypatch):
    from src.credential_manager import CredentialManager

    class FakeAdapter:
        async def health_ready_credential_names(self, policy):
            return set(await self.get_all_credential_states("antigravity"))

        async def get_all_credential_states(self, mode):
            return {
                "ultra.json": {
                    "disabled": False,
                    "tier": "ultra",
                    "model_cooldowns": {},
                }
            }

        async def get_credential(self, filename, mode):
            return {
                "access_token": "token",
                "project_id": "project",
                "expiry": "2999-01-01T00:00:00+00:00",
            }

        async def resolve_credential_network(self, filename, mode):
            return {"proxy_mode": "direct", "proxy_url": None}

    manager = CredentialManager()
    manager._initialized = True
    manager._storage_adapter = FakeAdapter()
    monkeypatch.setattr(
        manager,
        "ensure_antigravity_account_ready",
        lambda filename, data: async_value(data),
    )

    first = await manager.get_valid_credential(
        mode="antigravity", model_name="gemini-3.1-flash-image"
    )
    first_lease_id = first[1]["_image_lease_id"]
    assert await manager.release_image_credential("ultra.json", first_lease_id)

    second = await manager.get_valid_credential(
        mode="antigravity", model_name="gemini-3.1-flash-image"
    )
    second_lease_id = second[1]["_image_lease_id"]
    assert second_lease_id != first_lease_id
    assert not await manager.release_image_credential("ultra.json", first_lease_id)

    waiting = asyncio.create_task(
        manager.get_valid_credential(
            mode="antigravity", model_name="gemini-3.1-flash-image"
        )
    )
    await asyncio.sleep(0)
    assert not waiting.done()

    await manager.reset_image_account_leases()
    selected_after_reset = await asyncio.wait_for(waiting, timeout=1)
    assert selected_after_reset[0] == "ultra.json"
    await manager.release_image_credential(
        selected_after_reset[0], selected_after_reset[1]["_image_lease_id"]
    )

    selected_before_close = await manager.get_valid_credential(
        mode="antigravity", model_name="gemini-3.1-flash-image"
    )
    await manager.close()
    assert not await manager.release_image_credential(
        selected_before_close[0], selected_before_close[1]["_image_lease_id"]
    )


@pytest.mark.asyncio
async def test_image_credential_selection_prunes_removed_account_health(monkeypatch):
    from src.credential_manager import CredentialManager

    class FakeAdapter:
        async def health_ready_credential_names(self, policy):
            return set(await self.get_all_credential_states("antigravity"))

        async def get_all_credential_states(self, mode):
            return {
                "current.json": {
                    "disabled": False,
                    "tier": "pro",
                    "last_success": 0,
                    "model_cooldowns": {},
                }
            }

        async def get_credential(self, filename, mode):
            return {
                "access_token": "token",
                "project_id": "project",
                "expiry": "2999-01-01T00:00:00+00:00",
            }

        async def resolve_credential_network(self, filename, mode):
            return {"proxy_mode": "direct", "proxy_url": None}

    manager = CredentialManager()
    manager._initialized = True
    manager._storage_adapter = FakeAdapter()
    manager._image_runtime_health = {
        "removed.json": {"last_capacity_failure_at": time.time()},
    }
    monkeypatch.setattr(
        manager,
        "ensure_antigravity_account_ready",
        lambda filename, data: async_value(data),
    )

    selected = await manager.get_valid_credential(
        mode="antigravity", model_name="gemini-3.1-flash-image"
    )

    assert selected[0] == "current.json"
    assert "removed.json" not in manager._image_runtime_health


@pytest.mark.asyncio
@pytest.mark.parametrize("single_account", [False, True])
async def test_image_non_stream_recovers_from_503(
    monkeypatch, single_account,
):
    import httpx

    from src.api import antigravity

    class FakeCredentialManager:
        def __init__(self):
            self.selections = []
            self.outcomes = []
            self.releases = []

        async def get_valid_credential(self, **kwargs):
            excluded = set(kwargs.get("exclude_filenames") or set())
            self.selections.append(excluded)
            if "ultra.json" not in excluded:
                return "ultra.json", {
                    "access_token": "ultra-token",
                    "project_id": "ultra-project",
                    "tier": "ultra",
                    "user_email": "ultra@example.com",
                    "proxy_mode": "direct",
                    "_image_lease_id": "lease-ultra",
                }
            if not single_account and "pro.json" not in excluded:
                return "pro.json", {
                    "access_token": "pro-token",
                    "project_id": "pro-project",
                    "tier": "pro",
                    "user_email": "pro@example.com",
                    "proxy_mode": "direct",
                    "_image_lease_id": "lease-pro",
                }
            return None

        def record_image_account_outcome(self, credential_name, **kwargs):
            self.outcomes.append((credential_name, kwargs))

        async def release_image_credential(self, credential_name, lease_id):
            self.releases.append((credential_name, lease_id))
            return True

    manager = FakeCredentialManager()
    manager.hold_transient = AsyncMock()
    upstream_calls = []

    async def fake_resolve_dynamic_model(**kwargs):
        return (
            "gemini-3-flash-image"
            if kwargs["credential_name"] == "ultra.json"
            else "gemini-3.1-flash-image"
        )

    async def fake_wrap(request, model, project, user_email=None, credential_key=None):
        return {
            "project": project,
            "model": model,
            "request": request,
            "requestType": "image_gen",
        }, f"request-{project}"

    async def fake_image_post(**kwargs):
        upstream_calls.append(kwargs)
        if len(upstream_calls) == 1:
            response = httpx.Response(
                503,
                json={"error": "unavailable"} if single_account else {
                    "error": {"details": [{"reason": "MODEL_CAPACITY_EXHAUSTED"}]}
                },
            )
            return antigravity.ImageUpstreamResult(response, "sandbox", ())
        response = httpx.Response(
            200,
            json={"response": {"candidates": [], "usageMetadata": {}}},
        )
        return antigravity.ImageUpstreamResult(response, "prod", ())

    billing_records = []

    class FakeRecorder:
        async def record(self, **kwargs):
            billing_records.append(kwargs)
            return True

    alert = AsyncMock(return_value=True)
    persistent_error = AsyncMock(return_value=None)
    monkeypatch.setattr(antigravity, "credential_manager", manager)
    monkeypatch.setattr(antigravity, "get_antigravity_stream2nostream", lambda: async_value(True))
    monkeypatch.setattr(
        antigravity,
        "get_retry_config",
        lambda: async_value({"retry_enabled": True, "max_retries": 5, "retry_interval": 0}),
    )
    monkeypatch.setattr(antigravity, "get_auto_ban_error_codes", lambda: async_value([]))
    monkeypatch.setattr(
        antigravity,
        "resolve_dynamic_image_model_for_credential",
        fake_resolve_dynamic_model,
    )
    monkeypatch.setattr(antigravity, "wrap_cli_request", fake_wrap)
    monkeypatch.setattr(antigravity, "_post_image_generate", fake_image_post)
    monkeypatch.setattr(antigravity, "record_api_call_error", persistent_error)
    monkeypatch.setattr(antigravity, "record_api_call_success", AsyncMock(return_value=None))
    monkeypatch.setattr(antigravity, "get_billing_recorder", lambda: async_value(FakeRecorder()))
    monkeypatch.setattr(antigravity, "send_all_accounts_unavailable_alert", alert)
    monkeypatch.setattr(
        antigravity,
        "stream_request",
        lambda **kwargs: (_ for _ in ()).throw(AssertionError("image used streaming")),
    )

    response = await antigravity.non_stream_request(
        {
            "model": "gemini-3.1-flash-image",
            "request": {
                "contents": [{"role": "user", "parts": [{"text": "draw"}]}],
                "generationConfig": {"responseModalities": ["IMAGE"]},
            },
        },
        request_model="client-image-alias",
    )

    assert billing_records[0]['request_model'] == 'client-image-alias'
    assert response.status_code == (503 if single_account else 200)
    assert len(billing_records) == 1
    if single_account:
        # 单账号 + 无容量标记：账号级 503，换成没号可换，只能冷藏该账号。
        # 窗口长度由 failure policy 决定（配置默认档），链路层不再自带时长。
        from src.antigravity_failure_policy import DEFAULT_ACCOUNT_HOLD_SECONDS

        manager.hold_transient.assert_awaited_once()
        hold_kwargs = manager.hold_transient.await_args.kwargs
        assert manager.hold_transient.await_args.args == ("ultra.json",)
        assert hold_kwargs["status_code"] == 503
        assert hold_kwargs["mode"] == "antigravity"
        assert hold_kwargs["seconds"] == pytest.approx(DEFAULT_ACCOUNT_HOLD_SECONDS)
        assert hold_kwargs["relay_failure"] is False
        assert manager.selections == [set(), {"ultra.json"}]
        assert [call["json_body"]["project"] for call in upstream_calls] == ["ultra-project"]
        assert manager.releases == [("ultra.json", "lease-ultra")]
        persistent_error.assert_awaited_once()
        return
    # 模型级容量耗尽（MODEL_CAPACITY_EXHAUSTED）：换号恢复，不能冷藏健康账号
    manager.hold_transient.assert_not_awaited()
    assert manager.selections == [set(), {"ultra.json"}]
    assert [call["json_body"]["model"] for call in upstream_calls] == [
        "gemini-3-flash-image",
        "gemini-3.1-flash-image",
    ]
    assert manager.outcomes[0][0] == "ultra.json"
    assert manager.outcomes[0][1]["capacity_failure"] is True
    assert manager.outcomes[1][0] == "pro.json"
    assert manager.outcomes[1][1]["success"] is True
    assert manager.releases == [
        ("ultra.json", "lease-ultra"),
        ("pro.json", "lease-pro"),
    ]
    persistent_error.assert_not_awaited()
    alert.assert_not_awaited()


@pytest.mark.asyncio
async def test_all_image_capacity_failures_return_503_without_account_alert(monkeypatch):
    import httpx

    from src.api import antigravity

    class FakeCredentialManager:
        def __init__(self):
            self.outcomes = []
            self.releases = []

        async def get_valid_credential(self, **kwargs):
            excluded = set(kwargs.get("exclude_filenames") or set())
            for filename, tier in (("ultra.json", "ultra"), ("pro.json", "pro")):
                if filename not in excluded:
                    return filename, {
                        "access_token": f"token-{tier}",
                        "project_id": f"project-{tier}",
                        "tier": tier,
                        "proxy_mode": "direct",
                        "_image_lease_id": f"lease-{tier}",
                    }
            return None

        def record_image_account_outcome(self, credential_name, **kwargs):
            self.outcomes.append((credential_name, kwargs))

        async def release_image_credential(self, credential_name, lease_id):
            self.releases.append((credential_name, lease_id))
            return True

    manager = FakeCredentialManager()

    async def fake_image_post(**kwargs):
        response = httpx.Response(
            503,
            json={"error": {"details": [{"reason": "MODEL_CAPACITY_EXHAUSTED"}]}},
        )
        return antigravity.ImageUpstreamResult(response, "prod", ())

    async def fake_wrap(request, model, project, user_email=None, credential_key=None):
        return {
            "project": project,
            "model": model,
            "request": request,
            "requestType": "image_gen",
        }, f"request-{project}"

    class FakeRecorder:
        async def record(self, **kwargs):
            return True

    alert = AsyncMock(return_value=True)
    persistent_error = AsyncMock(return_value=None)
    monkeypatch.setattr(antigravity, "credential_manager", manager)
    monkeypatch.setattr(
        antigravity,
        "get_retry_config",
        lambda: async_value({"retry_enabled": True, "max_retries": 1, "retry_interval": 0}),
    )
    monkeypatch.setattr(antigravity, "get_auto_ban_error_codes", lambda: async_value([]))
    monkeypatch.setattr(
        antigravity,
        "resolve_dynamic_image_model_for_credential",
        lambda **kwargs: async_value(kwargs["requested_model"]),
    )
    monkeypatch.setattr(antigravity, "wrap_cli_request", fake_wrap)
    monkeypatch.setattr(antigravity, "_post_image_generate", fake_image_post)
    monkeypatch.setattr(antigravity, "record_api_call_error", persistent_error)
    monkeypatch.setattr(antigravity, "get_billing_recorder", lambda: async_value(FakeRecorder()))
    monkeypatch.setattr(antigravity, "send_all_accounts_unavailable_alert", alert)

    response = await antigravity.non_stream_request(
        {
            "model": "gemini-3.1-flash-image",
            "request": {"contents": [{"role": "user", "parts": [{"text": "draw"}]}]},
        }
    )

    assert response.status_code == 503
    assert [item[0] for item in manager.outcomes] == ["ultra.json", "pro.json"]
    assert all(item[1]["capacity_failure"] for item in manager.outcomes)
    assert manager.releases == [
        ("ultra.json", "lease-ultra"),
        ("pro.json", "lease-pro"),
    ]
    persistent_error.assert_not_awaited()
    alert.assert_not_awaited()


@pytest.mark.asyncio
async def test_image_non_stream_releases_account_when_request_is_cancelled(monkeypatch):
    from src.api import antigravity

    class FakeCredentialManager:
        def __init__(self):
            self.releases = []

        async def get_valid_credential(self, **kwargs):
            return "ultra.json", {
                "access_token": "ultra-token",
                "project_id": "ultra-project",
                "tier": "ultra",
                "proxy_mode": "direct",
                "_image_lease_id": "lease-ultra",
            }

        def record_image_account_outcome(self, credential_name, **kwargs):
            return None

        async def release_image_credential(self, credential_name, lease_id):
            self.releases.append((credential_name, lease_id))
            return True

    manager = FakeCredentialManager()
    entered_upstream = asyncio.Event()

    async def fake_image_post(**kwargs):
        entered_upstream.set()
        await asyncio.Event().wait()

    async def fake_wrap(request, model, project, user_email=None, credential_key=None):
        return {
            "project": project,
            "model": model,
            "request": request,
            "requestType": "image_gen",
        }, f"request-{project}"

    monkeypatch.setattr(antigravity, "credential_manager", manager)
    monkeypatch.setattr(
        antigravity,
        "get_retry_config",
        lambda: async_value({"retry_enabled": True, "max_retries": 1, "retry_interval": 0}),
    )
    monkeypatch.setattr(antigravity, "get_auto_ban_error_codes", lambda: async_value([]))
    monkeypatch.setattr(
        antigravity,
        "resolve_dynamic_image_model_for_credential",
        lambda **kwargs: async_value(kwargs["requested_model"]),
    )
    monkeypatch.setattr(antigravity, "wrap_cli_request", fake_wrap)
    monkeypatch.setattr(antigravity, "_post_image_generate", fake_image_post)

    task = asyncio.create_task(
        antigravity.non_stream_request(
            {
                "model": "gemini-3.1-flash-image",
                "request": {"contents": [{"role": "user", "parts": [{"text": "draw"}]}]},
            }
        )
    )
    await asyncio.wait_for(entered_upstream.wait(), timeout=1)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert manager.releases == [("ultra.json", "lease-ultra")]


@pytest.mark.asyncio
async def test_image_stream_uses_configured_route_and_releases_on_cancel(
    monkeypatch,
):
    from src.api import antigravity

    class FakeCredentialManager:
        def __init__(self):
            self.releases = []

        async def get_valid_credential(self, **kwargs):
            return "ultra.json", {
                "access_token": "ultra-token",
                "project_id": "ultra-project",
                "tier": "ultra",
                "proxy_mode": "direct",
                "_image_lease_id": "lease-ultra",
            }

        async def release_image_credential(self, credential_name, lease_id):
            self.releases.append((credential_name, lease_id))
            return True

    manager = FakeCredentialManager()
    entered_upstream = asyncio.Event()
    upstream_urls = []

    async def fake_stream_post_async(**kwargs):
        upstream_urls.append(kwargs["url"])
        entered_upstream.set()
        await asyncio.Event().wait()
        yield b"unreachable"

    monkeypatch.setattr(antigravity, "credential_manager", manager)
    monkeypatch.setattr(
        antigravity,
        "get_antigravity_api_url",
        lambda: async_value("https://antigravity.invalid"),
    )
    monkeypatch.setattr(
        antigravity,
        "wrap_cli_request",
        lambda *args, **kwargs: async_value(
            ({"project": "ultra-project", "request": {}}, "request-ultra")
        ),
    )
    monkeypatch.setattr(
        antigravity,
        "get_retry_config",
        lambda: async_value({"retry_enabled": True, "max_retries": 0, "retry_interval": 0}),
    )
    monkeypatch.setattr(antigravity, "get_auto_ban_error_codes", lambda: async_value([]))
    monkeypatch.setattr(antigravity, "stream_post_async", fake_stream_post_async)

    async def consume_stream():
        async for _ in antigravity.stream_request(
            {
                "model": "gemini-3.1-flash-image",
                "request": {"contents": [{"role": "user", "parts": [{"text": "draw"}]}]},
            }
        ):
            pass

    task = asyncio.create_task(consume_stream())
    await asyncio.wait_for(entered_upstream.wait(), timeout=1)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert manager.releases == [("ultra.json", "lease-ultra")]
    assert upstream_urls == [
        "https://antigravity.invalid/v1internal:streamGenerateContent?alt=sse"
    ]


@pytest.mark.asyncio
async def test_image_slot_wait_timeout_returns_429_without_releasing_owner(monkeypatch):
    from src import antigravity_pacing as pacing
    from src.api import antigravity

    class FakeCredentialManager:
        def __init__(self):
            self.releases = []
            self.outcomes = []

        async def get_valid_credential(self, **kwargs):
            if "ultra.json" in (kwargs.get("exclude_filenames") or set()):
                return None
            return "ultra.json", {
                "access_token": "token",
                "project_id": "project",
                "_image_lease_id": "lease-ultra",
            }

        async def release_image_credential(self, credential_name, lease_id):
            self.releases.append((credential_name, lease_id))

        def record_image_account_outcome(self, credential_name, **kwargs):
            self.outcomes.append((credential_name, kwargs))

    manager = FakeCredentialManager()
    monkeypatch.setattr(antigravity, "credential_manager", manager)
    monkeypatch.setenv("ANTIGRAVITY_PACING_ENABLED", "true")
    monkeypatch.setenv("ANTIGRAVITY_PACING_CONCURRENCY", "1")
    monkeypatch.setenv("ANTIGRAVITY_PACING_BASE_MS", "0")
    monkeypatch.setenv("ANTIGRAVITY_PACING_JITTER_PCT", "0")
    monkeypatch.setenv("ANTIGRAVITY_PACING_SLOT_WAIT_SECONDS", "0.01")
    monkeypatch.setattr(
        antigravity,
        "resolve_dynamic_image_model_for_credential",
        lambda **kwargs: async_value("gemini-3.1-flash-image"),
    )
    monkeypatch.setattr(
        antigravity,
        "wrap_cli_request",
        lambda *args, **kwargs: async_value(({"request": {}}, "request-id")),
    )

    async def unexpected_post(**kwargs):
        raise AssertionError("背压请求不应触达上游")

    monkeypatch.setattr(antigravity, "_post_image_generate", unexpected_post)
    pacing.reset_state()
    await pacing.acquire_limited_credential_slot("ultra.json")

    response = await antigravity.non_stream_request(
        {
            "model": "gemini-3.1-flash-image",
            "request": {
                "contents": [{"role": "user", "parts": [{"text": "draw"}]}],
                "generationConfig": {"responseModalities": ["IMAGE"]},
            },
        }
    )

    assert response.status_code == 429
    assert response.headers["retry-after"] == "1"
    assert manager.releases == [("ultra.json", "lease-ultra")]
    assert manager.outcomes == []
    assert pacing._SLOTS["ultra.json"].inflight == 1
    pacing.release_limited_credential_slot("ultra.json")
    pacing.reset_state()


@pytest.mark.asyncio
async def test_image_busy_account_switches_to_idle_account(monkeypatch):
    from types import SimpleNamespace
    from src import antigravity_pacing as pacing
    from src.api import antigravity

    accounts = {
        "ultra.json": {
            "access_token": "token-ultra",
            "project_id": "project-ultra",
            "_image_lease_id": "lease-ultra",
        },
        "flash.json": {
            "access_token": "token-flash",
            "project_id": "project-flash",
            "_image_lease_id": "lease-flash",
        },
    }

    class FakeCredentialManager:
        def __init__(self):
            self.releases = []

        async def get_valid_credential(self, **kwargs):
            excluded = kwargs.get("exclude_filenames") or set()
            for name, data in accounts.items():
                if name not in excluded:
                    return name, dict(data)
            return None

        async def release_image_credential(self, credential_name, lease_id):
            self.releases.append((credential_name, lease_id))

        def record_image_account_outcome(self, credential_name, **kwargs):
            return None

    manager = FakeCredentialManager()
    monkeypatch.setattr(antigravity, "credential_manager", manager)
    monkeypatch.setattr(
        antigravity,
        "get_retry_config",
        lambda: async_value({"retry_enabled": True, "max_retries": 1, "retry_interval": 0}),
    )
    monkeypatch.setenv("ANTIGRAVITY_PACING_ENABLED", "true")
    monkeypatch.setenv("ANTIGRAVITY_PACING_CONCURRENCY", "1")
    monkeypatch.setenv("ANTIGRAVITY_PACING_BASE_MS", "0")
    monkeypatch.setenv("ANTIGRAVITY_PACING_JITTER_PCT", "0")
    monkeypatch.setenv("ANTIGRAVITY_PACING_SLOT_WAIT_SECONDS", "0.01")
    monkeypatch.setattr(
        antigravity,
        "resolve_dynamic_image_model_for_credential",
        lambda **kwargs: async_value("gemini-3.1-flash-image"),
    )
    monkeypatch.setattr(
        antigravity,
        "wrap_cli_request",
        lambda *args, **kwargs: async_value(({"request": {}}, "request-id")),
    )
    monkeypatch.setattr(antigravity, "record_api_call_success", lambda *a, **k: async_value(None))
    monkeypatch.setattr(
        antigravity,
        "get_billing_recorder",
        lambda: async_value(SimpleNamespace(record=AsyncMock())),
    )
    upstream_tokens = []

    async def fake_post(**kwargs):
        upstream_tokens.append(kwargs["headers"]["Authorization"])
        return antigravity.ImageUpstreamResult(
            response=FakeResponse(200),
            host="upstream.invalid",
            attempts=(),
        )

    monkeypatch.setattr(antigravity, "_post_image_generate", fake_post)
    pacing.reset_state()
    await pacing.acquire_limited_credential_slot("ultra.json")
    try:
        response = await antigravity.non_stream_request(
            {
                "model": "gemini-3.1-flash-image",
                "request": {
                    "contents": [{"role": "user", "parts": [{"text": "draw"}]}],
                    "generationConfig": {"responseModalities": ["IMAGE"]},
                },
            }
        )
    finally:
        pacing.release_limited_credential_slot("ultra.json")
        pacing.reset_state()

    assert response.status_code == 200
    assert upstream_tokens == ["Bearer token-flash"]
    assert manager.releases == [
        ("ultra.json", "lease-ultra"),
        ("flash.json", "lease-flash"),
    ]


def test_capacity_exhausted_is_model_level_not_account_unavailable():
    from src.api.antigravity import is_image_model_capacity_exhausted

    assert is_image_model_capacity_exhausted(
        503,
        '{"error":{"details":[{"reason":"MODEL_CAPACITY_EXHAUSTED"}]}}',
    )
    assert not is_image_model_capacity_exhausted(503, "generic backend failure")
    assert not is_image_model_capacity_exhausted(429, "MODEL_CAPACITY_EXHAUSTED")


@pytest.mark.asyncio
async def test_image_outcome_helper_awaits_async_singleton_proxy(monkeypatch):
    from src.api import antigravity

    recorder = AsyncMock(return_value=None)
    manager = type("Manager", (), {"record_image_account_outcome": recorder})()
    monkeypatch.setattr(antigravity, "credential_manager", manager)

    await antigravity._record_image_account_outcome(
        "account.json",
        success=True,
        latency_seconds=1.25,
    )

    recorder.assert_awaited_once_with(
        "account.json",
        success=True,
        capacity_failure=False,
        latency_seconds=1.25,
    )


async def async_value(value):
    return value


# ---------------- 429 换号与归因（2026-11-26 图片 429 事故回归） ----------------


def test_image_ranking_puts_free_tier_last():
    from src.credential_manager import rank_antigravity_image_candidates

    ranked = rank_antigravity_image_candidates(
        {
            "free-a.json": {
                "disabled": False,
                "tier": "free",
                "rotation_order": 0,
                "model_cooldowns": {},
            },
            "pro-b.json": {
                "disabled": False,
                "tier": "pro",
                "rotation_order": 5,
                "model_cooldowns": {},
            },
            "free-c.json": {
                "disabled": False,
                "tier": "free",
                "rotation_order": 6,
                "model_cooldowns": {},
            },
        },
        model_name="gemini-3.1-flash-image",
    )

    assert ranked == ["pro-b.json", "free-a.json", "free-c.json"]


def test_image_ranking_keeps_free_tier_as_last_resort():
    """付费号全部冷却/停用时 free 号仍可用，不能把图片池打成空池。"""
    from src.credential_manager import rank_antigravity_image_candidates

    now = time.time()
    ranked = rank_antigravity_image_candidates(
        {
            "free-a.json": {
                "disabled": False,
                "tier": "free",
                "rotation_order": 0,
                "model_cooldowns": {},
            },
            "pro-b.json": {
                "disabled": False,
                "tier": "pro",
                "rotation_order": 1,
                "model_cooldowns": {"gemini-3.1-flash-image": now + 3600},
            },
        },
        model_name="gemini-3.1-flash-image",
        now=now,
    )

    assert ranked == ["free-a.json"]


def _quota_429_response(deadline):
    import httpx

    return httpx.Response(
        429,
        json={
            "error": {
                "code": 429,
                "details": [
                    {
                        "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                        "reason": "QUOTA_EXHAUSTED",
                        "metadata": {
                            "quotaResetTimeStamp": time.strftime(
                                "%Y-%m-%dT%H:%M:%SZ", time.gmtime(deadline)
                            )
                        },
                    }
                ],
            }
        },
    )


@pytest.mark.asyncio
async def test_image_quota_429_fails_over_to_next_account(monkeypatch):
    """free 号图片额度耗尽时换号，而不是把 429 直接甩给客户端。"""
    from src.api import antigravity

    class FakeCredentialManager:
        def __init__(self):
            self.selections = []
            self.releases = []

        async def get_valid_credential(self, **kwargs):
            excluded = set(kwargs.get("exclude_filenames") or set())
            self.selections.append(excluded)
            if "free.json" not in excluded:
                return "free.json", {
                    "access_token": "free-token",
                    "project_id": "free-project",
                    "tier": "free",
                    "proxy_mode": "direct",
                    "_image_lease_id": "lease-free",
                }
            if "pro.json" not in excluded:
                return "pro.json", {
                    "access_token": "pro-token",
                    "project_id": "pro-project",
                    "tier": "pro",
                    "proxy_mode": "direct",
                    "_image_lease_id": "lease-pro",
                }
            return None

        def record_image_account_outcome(self, credential_name, **kwargs):
            return None

        async def release_image_credential(self, credential_name, lease_id):
            self.releases.append((credential_name, lease_id))
            return True

    manager = FakeCredentialManager()
    manager.hold_transient = AsyncMock()
    upstream_calls = []

    async def fake_resolve_dynamic_model(**kwargs):
        return "gemini-3.1-flash-image"

    async def fake_wrap(request, model, project, user_email=None, credential_key=None):
        return {"project": project, "model": model, "request": request}, f"req-{project}"

    async def fake_image_post(**kwargs):
        upstream_calls.append(kwargs)
        if len(upstream_calls) == 1:
            return antigravity.ImageUpstreamResult(
                _quota_429_response(time.time() + 128 * 3600), "daily", ()
            )
        return antigravity.ImageUpstreamResult(
            __import__("httpx").Response(
                200, json={"response": {"candidates": [], "usageMetadata": {}}}
            ),
            "daily",
            (),
        )

    billing_records = []

    class FakeRecorder:
        async def record(self, **kwargs):
            billing_records.append(kwargs)
            return True

    alert = AsyncMock(return_value=True)
    monkeypatch.setattr(antigravity, "credential_manager", manager)
    monkeypatch.setattr(
        antigravity, "get_retry_config",
        lambda: async_value({"retry_enabled": True, "max_retries": 2, "retry_interval": 0}),
    )
    monkeypatch.setattr(antigravity, "get_auto_ban_error_codes", lambda: async_value([]))
    monkeypatch.setattr(antigravity, "resolve_dynamic_image_model_for_credential", fake_resolve_dynamic_model)
    monkeypatch.setattr(antigravity, "wrap_cli_request", fake_wrap)
    monkeypatch.setattr(antigravity, "_post_image_generate", fake_image_post)
    monkeypatch.setattr(antigravity, "record_api_call_error", AsyncMock(return_value=None))
    monkeypatch.setattr(antigravity, "record_api_call_success", AsyncMock(return_value=None))
    monkeypatch.setattr(antigravity, "get_billing_recorder", lambda: async_value(FakeRecorder()))
    monkeypatch.setattr(antigravity, "send_all_accounts_unavailable_alert", alert)

    response = await antigravity.non_stream_request(
        {
            "model": "gemini-3.1-flash-image",
            "request": {
                "contents": [{"role": "user", "parts": [{"text": "draw"}]}],
                "generationConfig": {"responseModalities": ["IMAGE"]},
            },
        },
    )

    assert response.status_code == 200
    assert [call["json_body"]["project"] for call in upstream_calls] == ["free-project", "pro-project"]
    assert manager.selections == [set(), {"free.json"}]
    assert manager.releases == [("free.json", "lease-free"), ("pro.json", "lease-pro")]
    manager.hold_transient.assert_not_awaited()
    alert.assert_not_awaited()
    assert len(billing_records) == 1


@pytest.mark.asyncio
async def test_image_429_all_accounts_exhausted_returns_reset_at_and_retry_after(monkeypatch):
    """所有账号都 429 时：透传 429，但带上恢复时刻与 Retry-After。"""
    from email.utils import format_datetime
    from datetime import datetime, timezone

    from src.api import antigravity

    class FakeCredentialManager:
        def __init__(self):
            self.tried = []

        async def get_valid_credential(self, **kwargs):
            excluded = set(kwargs.get("exclude_filenames") or set())
            for name in ("free.json", "pro.json"):
                if name not in excluded:
                    self.tried.append(name)
                    return name, {
                        "access_token": "token",
                        "project_id": name.replace(".json", "-project"),
                        "tier": "free" if name.startswith("free") else "pro",
                        "proxy_mode": "direct",
                        "_image_lease_id": f"lease-{name}",
                    }
            return None

        def record_image_account_outcome(self, credential_name, **kwargs):
            return None

        async def release_image_credential(self, credential_name, lease_id):
            return True

    manager = FakeCredentialManager()
    manager.hold_transient = AsyncMock()
    deadline = time.time() + 128 * 3600
    stamp = format_datetime(datetime.fromtimestamp(deadline, timezone.utc), usegmt=True)
    upstream_calls = []

    async def fake_resolve_dynamic_model(**kwargs):
        return "gemini-3.1-flash-image"

    async def fake_wrap(request, model, project, user_email=None, credential_key=None):
        return {"project": project, "model": model, "request": request}, f"req-{project}"

    async def fake_image_post(**kwargs):
        upstream_calls.append(kwargs)
        import httpx

        return antigravity.ImageUpstreamResult(
            httpx.Response(
                429,
                json={"error": {"details": [{"reason": "QUOTA_EXHAUSTED"}]}},
                headers={"retry-after": stamp},
            ),
            "daily",
            (),
        )

    billing_records = []

    class FakeRecorder:
        async def record(self, **kwargs):
            billing_records.append(kwargs)
            return True

    monkeypatch.setattr(antigravity, "credential_manager", manager)
    monkeypatch.setattr(
        antigravity, "get_retry_config",
        lambda: async_value({"retry_enabled": True, "max_retries": 5, "retry_interval": 0}),
    )
    monkeypatch.setattr(antigravity, "get_auto_ban_error_codes", lambda: async_value([]))
    monkeypatch.setattr(antigravity, "resolve_dynamic_image_model_for_credential", fake_resolve_dynamic_model)
    monkeypatch.setattr(antigravity, "wrap_cli_request", fake_wrap)
    monkeypatch.setattr(antigravity, "_post_image_generate", fake_image_post)
    monkeypatch.setattr(antigravity, "record_api_call_error", AsyncMock(return_value=None))
    monkeypatch.setattr(antigravity, "record_api_call_success", AsyncMock(return_value=None))
    monkeypatch.setattr(antigravity, "get_billing_recorder", lambda: async_value(FakeRecorder()))
    monkeypatch.setattr(
        antigravity, "send_all_accounts_unavailable_alert", AsyncMock(return_value=True)
    )

    response = await antigravity.non_stream_request(
        {
            "model": "gemini-3.1-flash-image",
            "request": {
                "contents": [{"role": "user", "parts": [{"text": "draw"}]}],
                "generationConfig": {"responseModalities": ["IMAGE"]},
            },
        },
    )

    assert response.status_code == 429
    # 两个账号都试过，说明 429 不再是一次即终止
    assert manager.tried == ["free.json", "pro.json"]
    assert len(upstream_calls) == 2
    # 归因：reason + 恢复时刻
    attribution = billing_records[-1]["rate_limit"]
    assert attribution.reason == "quota_exhausted"
    assert attribution.reset_at == pytest.approx(deadline, abs=2)
    # 客户端拿到可执行的 Retry-After
    header = response.headers.get("retry-after")
    assert header is not None and header.isdigit() and int(header) > 3600


@pytest.mark.asyncio
async def test_image_502_fails_over_once(monkeypatch):
    """502 与 429/503 同等对待：换一次账号再试。"""
    import httpx

    from src.api import antigravity

    class FakeCredentialManager:
        def __init__(self):
            self.tried = []

        async def get_valid_credential(self, **kwargs):
            excluded = set(kwargs.get("exclude_filenames") or set())
            for name in ("a.json", "b.json", "c.json"):
                if name not in excluded:
                    self.tried.append(name)
                    return name, {
                        "access_token": "token",
                        "project_id": name.replace(".json", "-project"),
                        "tier": "pro",
                        "proxy_mode": "direct",
                        "_image_lease_id": f"lease-{name}",
                    }
            return None

        def record_image_account_outcome(self, credential_name, **kwargs):
            return None

        async def release_image_credential(self, credential_name, lease_id):
            return True

    manager = FakeCredentialManager()
    manager.hold_transient = AsyncMock()
    upstream_calls = []

    async def fake_resolve_dynamic_model(**kwargs):
        return "gemini-3.1-flash-image"

    async def fake_wrap(request, model, project, user_email=None, credential_key=None):
        return {"project": project, "model": model, "request": request}, f"req-{project}"

    async def fake_image_post(**kwargs):
        upstream_calls.append(kwargs)
        if len(upstream_calls) == 1:
            return antigravity.ImageUpstreamResult(
                httpx.Response(502, json={"error": "bad gateway"}), "daily", ()
            )
        return antigravity.ImageUpstreamResult(
            httpx.Response(200, json={"response": {"candidates": [], "usageMetadata": {}}}),
            "daily",
            (),
        )

    class FakeRecorder:
        async def record(self, **kwargs):
            return True

    monkeypatch.setattr(antigravity, "credential_manager", manager)
    monkeypatch.setattr(
        antigravity, "get_retry_config",
        lambda: async_value({"retry_enabled": True, "max_retries": 5, "retry_interval": 0}),
    )
    monkeypatch.setattr(antigravity, "get_auto_ban_error_codes", lambda: async_value([]))
    monkeypatch.setattr(antigravity, "resolve_dynamic_image_model_for_credential", fake_resolve_dynamic_model)
    monkeypatch.setattr(antigravity, "wrap_cli_request", fake_wrap)
    monkeypatch.setattr(antigravity, "_post_image_generate", fake_image_post)
    monkeypatch.setattr(antigravity, "record_api_call_error", AsyncMock(return_value=None))
    monkeypatch.setattr(antigravity, "record_api_call_success", AsyncMock(return_value=None))
    monkeypatch.setattr(antigravity, "get_billing_recorder", lambda: async_value(FakeRecorder()))
    monkeypatch.setattr(antigravity, "send_all_accounts_unavailable_alert", AsyncMock(return_value=True))

    response = await antigravity.non_stream_request(
        {
            "model": "gemini-3.1-flash-image",
            "request": {"contents": [{"role": "user", "parts": [{"text": "draw"}]}]},
        }
    )

    assert response.status_code == 200
    assert manager.tried == ["a.json", "b.json"]
    assert [call["json_body"]["project"] for call in upstream_calls] == ["a-project", "b-project"]


@pytest.mark.asyncio
async def test_image_failover_is_capped_at_one_switch(monkeypatch):
    """只换一次账号：3 个号全 429 时只尝试前两个，不做第三次。"""
    import httpx

    from src.api import antigravity

    class FakeCredentialManager:
        def __init__(self):
            self.tried = []

        async def get_valid_credential(self, **kwargs):
            excluded = set(kwargs.get("exclude_filenames") or set())
            for name in ("a.json", "b.json", "c.json"):
                if name not in excluded:
                    self.tried.append(name)
                    return name, {
                        "access_token": "token",
                        "project_id": name.replace(".json", "-project"),
                        "tier": "pro",
                        "proxy_mode": "direct",
                        "_image_lease_id": f"lease-{name}",
                    }
            return None

        def record_image_account_outcome(self, credential_name, **kwargs):
            return None

        async def release_image_credential(self, credential_name, lease_id):
            return True

    manager = FakeCredentialManager()
    upstream_calls = []

    async def fake_resolve_dynamic_model(**kwargs):
        return "gemini-3.1-flash-image"

    async def fake_wrap(request, model, project, user_email=None, credential_key=None):
        return {"project": project, "model": model, "request": request}, f"req-{project}"

    async def fake_image_post(**kwargs):
        upstream_calls.append(kwargs)
        return antigravity.ImageUpstreamResult(
            httpx.Response(
                429,
                json={"error": {"details": [{"reason": "QUOTA_EXHAUSTED"}]}},
            ),
            "daily",
            (),
        )

    class FakeRecorder:
        async def record(self, **kwargs):
            return True

    monkeypatch.setattr(antigravity, "credential_manager", manager)
    monkeypatch.setattr(
        antigravity, "get_retry_config",
        # 配置允许 4 次尝试，图片链路仍应只换一次
        lambda: async_value({"retry_enabled": True, "max_retries": 3, "retry_interval": 0}),
    )
    monkeypatch.setattr(antigravity, "get_auto_ban_error_codes", lambda: async_value([]))
    monkeypatch.setattr(antigravity, "resolve_dynamic_image_model_for_credential", fake_resolve_dynamic_model)
    monkeypatch.setattr(antigravity, "wrap_cli_request", fake_wrap)
    monkeypatch.setattr(antigravity, "_post_image_generate", fake_image_post)
    monkeypatch.setattr(antigravity, "record_api_call_error", AsyncMock(return_value=None))
    monkeypatch.setattr(antigravity, "record_api_call_success", AsyncMock(return_value=None))
    monkeypatch.setattr(antigravity, "get_billing_recorder", lambda: async_value(FakeRecorder()))
    monkeypatch.setattr(antigravity, "send_all_accounts_unavailable_alert", AsyncMock(return_value=True))

    response = await antigravity.non_stream_request(
        {
            "model": "gemini-3.1-flash-image",
            "request": {"contents": [{"role": "user", "parts": [{"text": "draw"}]}]},
        }
    )

    assert response.status_code == 429
    assert manager.tried == ["a.json", "b.json"]   # c.json 不再尝试
    assert len(upstream_calls) == 2
    assert response.headers.get("retry-after")
