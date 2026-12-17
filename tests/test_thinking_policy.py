"""思考策略：能力表归一 + 两条通道的实际下发 + 密钥级覆盖。"""

import pytest

import src.claude_routing as claude_routing
from src.thinking_policy import apply_policy, caps_for, normalize_policy
from src.converter.gemini_fix import normalize_gemini_request


def _request(model):
    return {
        "model": model,
        "contents": [{"role": "user", "parts": [{"text": "hi"}]}],
        "generationConfig": {"maxOutputTokens": 1024},
    }


@pytest.fixture
def policy(monkeypatch):
    """按用例设置当前请求的策略。"""

    def _set(value):
        monkeypatch.setattr(claude_routing, "key_thinking_policy", lambda: value)

    return _set


class TestCapabilities:
    @pytest.mark.parametrize(
        "model,mode,closable,min_budget,lowest",
        [
            ("gemini-2.5-flash-lite", "budget", True, 128, None),
            ("gemini-2.5-flash", "budget", True, 128, None),
            ("gemini-2.5-pro", "budget", False, 128, None),
            ("gemini-3.8-flash", "tier", False, 32, "MINIMAL"),
            ("gemini-3.5-flash", "tier", False, 32, "MINIMAL"),
            ("gemini-3.1-pro", "tier", False, 32, "LOW"),
            ("gemini-3.1-flash-lite", "none", False, None, None),
            ("gemini-3.5-flash-lite", "none", False, None, None),
        ],
    )
    def test_family_caps(self, model, mode, closable, min_budget, lowest):
        caps = caps_for(model)
        assert caps is not None, model
        assert (caps.mode, caps.closable, caps.min_budget, caps.lowest_level) == (
            mode,
            closable,
            min_budget,
            lowest,
        )

    def test_lite_family_is_not_shadowed_by_flash(self):
        # 3.5-flash-lite 必须先于 3.5-flash 命中
        assert caps_for("gemini-3.5-flash-lite").mode == "none"
        assert caps_for("gemini-3.5-flash").mode == "tier"

    def test_unknown_model_has_no_caps(self):
        assert caps_for("gemini-9-nova") is None
        assert caps_for("claude-opus-4-6").mode if caps_for("claude-opus-4-6") else True


class TestApplyPolicy:
    def test_auto_keeps_client_request(self):
        assert apply_policy("gemini-3.8-flash", "HIGH", None, "auto") == ("HIGH", None)
        assert apply_policy("gemini-2.5-flash", None, 8192, "auto") == (None, 8192)

    def test_off_closes_closable_budget_models(self):
        assert apply_policy("gemini-2.5-flash-lite", None, None, "off") == (None, 0)
        assert apply_policy("gemini-2.5-flash", None, 8192, "off") == (None, 0)

    def test_off_uses_min_budget_when_closing_is_impossible(self):
        assert apply_policy("gemini-2.5-pro", None, 8192, "off") == (None, 128)

    def test_lowest_pins_min_budget(self):
        assert apply_policy("gemini-2.5-flash", None, 24576, "lowest") == (None, 128)

    def test_tier_models_fall_back_to_lowest_tier(self):
        assert apply_policy("gemini-3.8-flash", "HIGH", None, "off") == ("MINIMAL", None)
        assert apply_policy("gemini-3.1-pro", "HIGH", None, "lowest") == ("LOW", None)

    def test_models_without_declared_thinking_are_untouched(self):
        assert apply_policy("gemini-3.1-flash-lite", None, None, "off") == (None, None)
        assert apply_policy("gemini-9-nova", "HIGH", None, "lowest") == ("HIGH", None)

    def test_invalid_policy_falls_back_to_auto(self):
        assert normalize_policy("bogus") == "auto"
        assert normalize_policy(None) == "auto"
        assert normalize_policy("OFF") == "off"


@pytest.mark.asyncio
class TestRequestNormalization:
    async def test_geminicli_off_disables_budget(self, policy):
        policy("off")
        out = await normalize_gemini_request(_request("gemini-2.5-flash-lite"), mode="geminicli")
        assert out["generationConfig"]["thinkingConfig"] == {
            "thinkingBudget": 0,
            "includeThoughts": False,
        }

    async def test_geminicli_lowest_uses_low_level_for_tier_models(self, policy):
        policy("lowest")
        out = await normalize_gemini_request(_request("gemini-3.8-flash-high"), mode="geminicli")
        assert out["generationConfig"]["thinkingConfig"] == {
            "thinkingLevel": "LOW",
            "includeThoughts": False,
        }
        assert out["model"] == "gemini-3.8-flash"

    async def test_antigravity_off_downgrades_explicit_tier(self, policy):
        policy("off")
        out = await normalize_gemini_request(_request("gemini-3.8-flash-high"), mode="antigravity")
        assert out["model"] == "gemini-3.8-flash-low"

    async def test_antigravity_lowest_uses_extra_low_for_35_family(self, policy):
        policy("lowest")
        out = await normalize_gemini_request(_request("gemini-3.5-flash"), mode="antigravity")
        assert out["model"] == "gemini-3.5-flash-extra-low"

    async def test_antigravity_budget_zero_drops_thoughts(self, policy):
        policy("off")
        out = await normalize_gemini_request(_request("gemini-2.5-flash"), mode="antigravity")
        assert out["generationConfig"]["thinkingConfig"] == {
            "thinkingBudget": 0,
            "includeThoughts": False,
        }

    async def test_auto_leaves_bare_38_on_tiered(self, policy):
        policy("auto")
        out = await normalize_gemini_request(_request("gemini-3.8-flash"), mode="antigravity")
        assert out["model"] == "gemini-3.8-flash-tiered"

    async def test_antigravity_hydrogen_keeps_thinking_level(self, policy):
        """1.5.31 CLI 实抓：4 系请求同时带档位化模型 ID 和 thinkingLevel。"""
        policy("auto")
        out = await normalize_gemini_request(_request("gemini-4-hydrogen-high"), mode="antigravity")
        assert out["model"] == "gemini-4-hydrogen-high"
        assert out["generationConfig"]["thinkingConfig"]["thinkingLevel"] == "HIGH"

        low = await normalize_gemini_request(_request("gemini-4-hydrogen-low"), mode="antigravity")
        assert low["model"] == "gemini-4-hydrogen-low"
        assert low["generationConfig"]["thinkingConfig"]["thinkingLevel"] == "LOW"


@pytest.mark.asyncio
class TestKeyOverride:
    async def test_key_value_wins_over_global(self, monkeypatch):
        from config import get_model_thinking_policy

        async def global_auto():
            return "auto"

        monkeypatch.setattr(
            "src.claude_routing._resolve_thinking_policy",
            claude_routing._resolve_thinking_policy,
        )
        monkeypatch.setattr("config.get_model_thinking_policy", global_auto)
        assert await claude_routing._resolve_thinking_policy("off") == "off"

    async def test_inherit_uses_global(self, monkeypatch):
        async def global_lowest():
            return "lowest"

        monkeypatch.setattr("config.get_model_thinking_policy", global_lowest)
        assert await claude_routing._resolve_thinking_policy("inherit") == "lowest"
        assert await claude_routing._resolve_thinking_policy(None) == "lowest"

    async def test_dirty_value_is_treated_as_inherit(self, monkeypatch):
        async def global_off():
            return "off"

        monkeypatch.setattr("config.get_model_thinking_policy", global_off)
        assert await claude_routing._resolve_thinking_policy("garbage") == "off"


class TestHydrogenFour:
    """4 系（生产实抓）：目录只有档位化 ID，裸名需映射到 defaultAgentModelId。"""

    def test_bare_name_maps_to_default_agent_model(self):
        from src.converter.gemini_fix import map_antigravity_gemini_model

        assert map_antigravity_gemini_model("gemini-4-hydrogen", None, None) == "gemini-4-hydrogen-high"

    @pytest.mark.parametrize(
        "model",
        [
            "gemini-4-hydrogen-low",
            "gemini-4-hydrogen-medium",
            "gemini-4-hydrogen-high",
            "gemini-4-hydrogen-xhigh",
            "gemini-4-hydrogen-tiered-high",
            "gemini-4-hydrogen-tiered-xhigh",
            "gemini-4-hydrogen-sonar",
        ],
    )
    def test_explicit_ids_pass_through(self, model):
        from src.converter.gemini_fix import map_antigravity_gemini_model

        assert map_antigravity_gemini_model(model, None, None) == model

    def test_every_hydrogen_id_has_server_enum(self):
        from src.antigravity_model_catalog import get_model_enum

        assert get_model_enum("gemini-4-hydrogen-high") == "MODEL_PLACEHOLDER_M525"
        assert get_model_enum("gemini-4-hydrogen-low") == "MODEL_PLACEHOLDER_M527"
        assert get_model_enum("gemini-4-hydrogen-xhigh") == "MODEL_PLACEHOLDER_M528"
        assert get_model_enum("gemini-4-hydrogen-tiered-xhigh") == "MODEL_PLACEHOLDER_M531"
        assert get_model_enum("gemini-4-hydrogen-sonar") == "MODEL_PLACEHOLDER_M578"

    def test_policy_downgrades_xhigh_to_lowest_tier(self):
        from src.converter.gemini_fix import map_antigravity_gemini_model
        from src.thinking_policy import apply_policy

        level, budget = apply_policy("gemini-4-hydrogen-xhigh", None, None, "off")
        assert (level, budget) == ("MINIMAL", None)
        assert map_antigravity_gemini_model("gemini-4-hydrogen-xhigh", level, budget, "off") == "gemini-4-hydrogen-low"

    def test_sonar_is_not_reranked(self):
        assert apply_policy("gemini-4-hydrogen-sonar", None, None, "off") == (None, None)

    async def test_geminicli_routes_hydrogen_by_tier_id(self, policy):
        policy("auto")
        out = await normalize_gemini_request(_request("gemini-4-hydrogen"), mode="geminicli")
        assert out["model"] == "gemini-4-hydrogen-high"
        # 4 系思考深度靠档位表达，不能同时发 thinkingLevel
        assert "thinkingConfig" not in out["generationConfig"]

    async def test_antigravity_routes_hydrogen_by_tier_id(self, policy):
        policy("lowest")
        out = await normalize_gemini_request(_request("gemini-4-hydrogen-xhigh"), mode="antigravity")
        assert out["model"] == "gemini-4-hydrogen-low"

    def test_carbon_and_neon_default_to_high_tier(self):
        from src.converter.gemini_fix import map_antigravity_gemini_model
        from src.antigravity_model_catalog import get_model_enum

        assert map_antigravity_gemini_model("gemini-4-carbon", None, None) == "gemini-4-carbon-high"
        assert map_antigravity_gemini_model("gemini-4-neon", None, None) == "gemini-4-neon-high"
        assert get_model_enum("gemini-4-carbon-high") == "MODEL_PLACEHOLDER_M427"
        assert get_model_enum("gemini-4-neon-high") == "MODEL_PLACEHOLDER_M532"

    def test_carbon_explicit_disabled_id_still_passes_through(self):
        from src.converter.gemini_fix import map_antigravity_gemini_model
        from src.antigravity_model_catalog import get_model_enum

        assert map_antigravity_gemini_model("gemini-4-carbon-disabled", None, None) == "gemini-4-carbon-disabled"
        assert get_model_enum("gemini-4-carbon-disabled") == "MODEL_PLACEHOLDER_M670"

    def test_unregistered_four_tier_falls_back_to_default(self):
        from src.converter.gemini_fix import map_antigravity_gemini_model

        # carbon 上游没有 xhigh 档，回落到 -high，而不是透传到不存在的 ID
        assert map_antigravity_gemini_model("gemini-4-carbon-xhigh", None, None) == "gemini-4-carbon-high"
        assert map_antigravity_gemini_model("gemini-4-neon-xhigh", None, None) == "gemini-4-neon-xhigh"

    def test_carbon_lowest_policy_uses_low_tier(self):
        from src.converter.gemini_fix import map_antigravity_gemini_model
        from src.thinking_policy import apply_policy

        level, budget = apply_policy("gemini-4-carbon-high", None, None, "off")
        assert (level, budget) == ("MINIMAL", None)
        assert map_antigravity_gemini_model("gemini-4-carbon-high", level, budget, "off") == "gemini-4-carbon-low"
