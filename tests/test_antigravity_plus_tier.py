"""Google AI Plus（paidTier id=g1-plus-tier）在三条映射链路上的兼容性。

2026-12-01 生产实测（47.88.89.58）：Google AI Plus 账号的 loadCodeAssist
paidTier 为 ``id="g1-plus-tier"``、``name="Antigravity Starter Quota"``，与免费
档同名。三处映射都必须先按 id 命中 plus，避免按名字误判成 free：

- ``src.api.antigravity.classify_paid_tier``：面板实时档位 kind（已有专项文件）；
- ``src.antigravity_quota_sweep._tier_from_paid_tier``：写回库内 tier；
- ``src.google_oauth_api._map_tier``：登录/检验时保存的 subscription_tier；
- ``src.antigravity_telemetry._wire_tier``：遥测订阅层级名。
"""

import pytest

from src.antigravity_quota_sweep import _tier_from_paid_tier
from src.antigravity_telemetry import _wire_tier
from src.google_oauth_api import _map_tier


@pytest.mark.parametrize(
    ("tier_id", "tier_name", "expected"),
    [
        ("g1-plus-tier", "Antigravity Starter Quota", "plus"),
        ("g1-plus-tier", None, "plus"),
        ("unknown-tier", "Google AI Plus", "plus"),
        ("g1-plus-tier", "Google AI Plus", "plus"),
        ("g1-ultra-tier", "Google AI Ultra", "ultra"),
        ("ws-ai-ultra-business-tier", "Gemini Business", "ultra"),
        ("g1-pro-tier", "Google AI Pro", "pro"),
        ("free-tier", "Antigravity Starter Quota", "free"),
    ],
)
def test_map_tier_recognizes_plus(tier_id, tier_name, expected):
    assert _map_tier(tier_name, tier_id, is_paid=True) == expected


@pytest.mark.parametrize(
    ("paid_tier", "expected"),
    [
        ({"id": "g1-plus-tier", "name": "Antigravity Starter Quota"}, "plus"),
        ({"id": "", "name": "Google AI Plus"}, "plus"),
        ({"id": "g1-ultra-tier", "name": "Google AI Ultra"}, "ultra"),
        ({"id": "ws-ai-ultra-business-tier", "name": "Gemini Business"}, "ultra"),
        ({"id": "g1-pro-tier", "name": "Google AI Pro"}, "pro"),
        ({"id": "free-tier", "name": "Antigravity Starter Quota"}, "free"),
    ],
)
def test_quota_sweep_tier_recognizes_plus(paid_tier, expected):
    assert _tier_from_paid_tier(paid_tier) == expected


@pytest.mark.parametrize(
    ("stored_tier", "expected"),
    [
        ("plus", "g1-plus-tier"),
        ("g1-plus-tier", "g1-plus-tier"),
        ("pro", "g1-pro-tier"),
        ("free", "g1-free-tier"),
    ],
)
def test_telemetry_wire_tier_recognizes_plus(stored_tier, expected):
    assert _wire_tier(stored_tier) == expected
