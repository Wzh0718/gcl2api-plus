"""真实 thoughtSignature 必须原样往返，skip marker 只在缺失时兜底。

依据：2026-11-30 用生产账号实测两轮 toolcall 往返（gemini-3.1-flash-lite,
get_weather），把上游返回的 216 字节签名原样回传仍返回 200，说明签名不绑定
本地生成的内容。此前无条件替换成固定常量 ``skip_thought_signature_validator``，
会让每一轮 toolcall 都带同一个 41 字节字符串——真实客户端每轮签名都不同，
固定值本身就是可识别特征。
"""

from src.converter.thoughtSignature_fix import (
    SKIP_THOUGHT_SIGNATURE_VALIDATOR,
    decode_tool_id_and_signature,
    encode_tool_id_with_signature,
)

REAL_SIGNATURE = "Ep0BCpoBAVjVB3t0nufR0CJXBR0nFzVJSvQfgG7hAAAAEXAMPLE"


def test_normalize_keeps_real_signature_from_upstream():
    from src.converter.gemini_fix import _normalize_part_thought_signature

    part = {
        "functionCall": {"id": "call_1", "name": "get_weather", "args": {"city": "Paris"}},
        "thoughtSignature": REAL_SIGNATURE,
    }
    normalized = _normalize_part_thought_signature(part, "gemini-3.1-flash-lite")

    assert normalized["thoughtSignature"] == REAL_SIGNATURE
    assert normalized["thoughtSignature"] != SKIP_THOUGHT_SIGNATURE_VALIDATOR


def test_normalize_falls_back_to_skip_marker_when_missing():
    from src.converter.gemini_fix import _normalize_part_thought_signature

    part = {"functionCall": {"id": "call_1", "name": "get_weather", "args": {}}}
    normalized = _normalize_part_thought_signature(part, "gemini-3.1-flash-lite")

    assert normalized["thoughtSignature"] == SKIP_THOUGHT_SIGNATURE_VALIDATOR


def test_normalize_falls_back_on_blank_signature():
    from src.converter.gemini_fix import _normalize_part_thought_signature

    part = {"functionCall": {"id": "call_1", "name": "x", "args": {}}, "thoughtSignature": "   "}
    normalized = _normalize_part_thought_signature(part, "gemini-3.1-flash-lite")

    assert normalized["thoughtSignature"] == SKIP_THOUGHT_SIGNATURE_VALIDATOR


def test_normalize_keeps_claude_parts_untouched():
    """Claude 模型分支本来就不改写签名，这条防止回归。"""
    from src.converter.gemini_fix import _normalize_part_thought_signature

    part = {"functionCall": {"id": "call_1", "name": "x", "args": {}}}
    normalized = _normalize_part_thought_signature(part, "claude-opus-4-5")

    assert "thoughtSignature" not in normalized


def test_anthropic_tool_use_roundtrips_the_encoded_signature():
    """下游把签名编码进 tool_use.id 时，出站必须解出来用真实签名。"""
    from src.converter.anthropic2gemini import convert_messages_to_contents

    encoded_id = encode_tool_id_with_signature("call_abc", REAL_SIGNATURE)
    original_id, decoded = decode_tool_id_and_signature(encoded_id)
    assert original_id == "call_abc"
    assert decoded == REAL_SIGNATURE

    messages = [
            {"role": "user", "content": "weather in Paris?"},
            {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": encoded_id, "name": "get_weather",
                     "input": {"city": "Paris"}},
                ],
            },
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": encoded_id,
                     "content": "22C, clear"},
                ],
            },
    ]

    converted = convert_messages_to_contents(messages)
    parts = []
    for content in converted or []:
        parts.extend(content.get("parts") or [])

    fc_part = next(p for p in parts if "functionCall" in p)
    assert fc_part["thoughtSignature"] == REAL_SIGNATURE
    assert fc_part["functionCall"]["id"] == "call_abc"


def test_anthropic_tool_use_without_signature_uses_skip_marker():
    from src.converter.anthropic2gemini import convert_messages_to_contents

    messages = [
            {"role": "user", "content": "weather in Paris?"},
            {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": "call_plain", "name": "get_weather",
                     "input": {"city": "Paris"}},
                ],
            },
    ]

    converted = convert_messages_to_contents(messages)
    parts = []
    for content in converted or []:
        parts.extend(content.get("parts") or [])

    fc_part = next(p for p in parts if "functionCall" in p)
    assert fc_part["thoughtSignature"] == SKIP_THOUGHT_SIGNATURE_VALIDATOR
    assert fc_part["functionCall"]["id"] == "call_plain"
