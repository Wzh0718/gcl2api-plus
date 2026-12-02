"""模型思考等级策略：全局配置 + 密钥级覆盖 + 每模型最低档归一。

数据来源（逆向实时抓包，见 quota_probe_raw.json / fetchAvailableModels）：
- 2.5 系：thinkingBudget 是数值语义（2.5-flash / 2.5-flash-lite = -1 动态，
  2.5-pro = 1024），minThinkingBudget = 128；budget = 0 可真正关闭思考。
- 3.x 系：思考深度由模型档位后缀表达，thinkingBudget 是上游固定值
  （-low = 1000、-medium = 4000、-high / -tiered = -1），无法用 budget = 0 关闭。
  3.5 家族最低档为 -extra-low（1000），3.6/3.7/3.8 最低档为 -low（1000）。
- 3.1-flash-lite / 3.5-flash-lite：上游未下发 supportsThinking / thinkingBudget
  （3.1-flash-lite 抓包里连字段都没有），只能裸名透传，不主动下发 thinkingConfig。

策略（全局 `model_thinking_policy`，密钥级 `thinking_policy` 可覆盖）：
- auto   允许思考，完全按客户端请求与模型后缀（历史行为）
- lowest 不允许提档：把请求压到该模型的最低可用档
- off    优先不思考：2.5 发 thinkingBudget=0；3.x 无关闭能力，退到最低档
"""

from dataclasses import dataclass
from typing import Optional, Tuple


THINKING_POLICIES = ("auto", "lowest", "off")
DEFAULT_THINKING_POLICY = "auto"

# 密钥级取值：inherit 表示回落到全局配置
KEY_THINKING_POLICIES = ("inherit",) + THINKING_POLICIES

_SUFFIXES = (
    "-maxthinking", "-nothinking",
    "-minimal", "-medium", "-search", "-think",
    "-high", "-max", "-low",
)

_FEATURE_PREFIXES = ("假流式/", "流式抗截断/", "抗截断/")


@dataclass(frozen=True)
class ThinkingCaps:
    """一个模型家族的思考能力。"""

    family: str
    # "budget"：thinkingBudget 数值语义，可用 0 关闭
    # "tier"  ：思考深度由模型档位后缀表达，无法关闭
    # "none"  ：上游未声明思考能力，不透传任何 thinking 配置
    mode: str
    closable: bool
    min_budget: Optional[int]
    lowest_level: Optional[str]  # tier 家族的最低档在档位表中的键（MINIMAL / LOW）


# 前缀匹配，长前缀在前，避免 3.5-flash 吃掉 3.5-flash-lite
_CAPS: Tuple[Tuple[str, ThinkingCaps], ...] = (
    ("gemini-2.5-flash-lite", ThinkingCaps("gemini-2.5-flash-lite", "budget", True, 128, None)),
    ("gemini-2.5-flash", ThinkingCaps("gemini-2.5-flash", "budget", True, 128, None)),
    ("gemini-2.5-pro", ThinkingCaps("gemini-2.5-pro", "budget", False, 128, None)),
    ("gemini-3.5-flash-lite", ThinkingCaps("gemini-3.5-flash-lite", "none", False, None, None)),
    ("gemini-3.1-flash-lite", ThinkingCaps("gemini-3.1-flash-lite", "none", False, None, None)),
    ("gemini-3.5-flash", ThinkingCaps("gemini-3.5-flash", "tier", False, 32, "MINIMAL")),
    ("gemini-3.6-flash", ThinkingCaps("gemini-3.6-flash", "tier", False, 32, "MINIMAL")),
    ("gemini-3.7-flash", ThinkingCaps("gemini-3.7-flash", "tier", False, 32, "MINIMAL")),
    ("gemini-3.8-flash", ThinkingCaps("gemini-3.8-flash", "tier", False, 32, "MINIMAL")),
    ("gemini-3.1-pro", ThinkingCaps("gemini-3.1-pro", "tier", False, 32, "LOW")),
    ("gemini-3-flash", ThinkingCaps("gemini-3-flash", "tier", False, 32, "LOW")),
    # 4 系：目录只下发档位化 ID，最低档 -low；-sonar 是独立变体，不参与档位归一
    ("gemini-4-hydrogen-sonar", ThinkingCaps("gemini-4-hydrogen-sonar", "none", False, None, None)),
    ("gemini-4-hydrogen", ThinkingCaps("gemini-4-hydrogen", "tier", False, 32, "MINIMAL")),
    ("gemini-4-carbon", ThinkingCaps("gemini-4-carbon", "tier", False, 32, "MINIMAL")),
    ("gemini-4-neon", ThinkingCaps("gemini-4-neon", "tier", False, 32, "MINIMAL")),
)


def normalize_policy(value: object, default: str = DEFAULT_THINKING_POLICY) -> str:
    """把任意输入归一为合法策略值。"""
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in THINKING_POLICIES:
            return lowered
    return default


def strip_feature_prefix(model: str) -> str:
    """去掉「假流式/」等网关功能前缀。"""
    result = (model or "").lower()
    for prefix in _FEATURE_PREFIXES:
        if result.startswith(prefix):
            result = result[len(prefix):]
    return result


def base_model_name(model: str) -> str:
    """去掉档位/思考后缀，得到家族基础名。"""
    result = strip_feature_prefix(model)
    changed = True
    while changed:
        changed = False
        for suffix in _SUFFIXES:
            if result.endswith(suffix):
                result = result[: -len(suffix)]
                changed = True
    if result.endswith("-preview"):
        result = result[: -len("-preview")]
    return result


def caps_for(model: str) -> Optional[ThinkingCaps]:
    """返回模型家族的思考能力；未登记家族返回 None（不干预）。"""
    base = base_model_name(model)
    for prefix, caps in _CAPS:
        if base == prefix or base.startswith(prefix + "-"):
            return caps
    return None


def apply_policy(
    model: str,
    thinking_level: Optional[str],
    thinking_budget: Optional[int],
    policy: str,
) -> Tuple[Optional[str], Optional[int]]:
    """按策略改写思考参数。

    返回 (thinking_level, thinking_budget)，二者互斥：
    - auto：原样返回；
    - off：2.5 系给 budget = 0（真正关闭），3.x 无关闭能力退最低档，
      lite/未声明家族保持不配置；
    - lowest：2.5 系给 minThinkingBudget，3.x 给最低档。
    """
    normalized = normalize_policy(policy)
    if normalized == "auto":
        return thinking_level, thinking_budget

    caps = caps_for(model)
    if caps is None or caps.mode == "none":
        # 上游未声明思考能力：不主动构造 thinkingConfig，避免 400
        return thinking_level, thinking_budget

    if caps.mode == "budget":
        if normalized == "off" and caps.closable:
            return None, 0
        lowest = caps.min_budget if caps.min_budget is not None else 128
        return None, lowest

    # tier 家族：只能用最低档表达「不许提档 / 尽量不思考」
    return caps.lowest_level or "LOW", None


def describe(model: str, policy: str) -> dict:
    """调试/日志用的能力快照。"""
    caps = caps_for(model)
    return {
        "model": model,
        "base": base_model_name(model),
        "policy": normalize_policy(policy),
        "mode": caps.mode if caps else None,
        "closable": caps.closable if caps else None,
        "min_budget": caps.min_budget if caps else None,
        "lowest_level": caps.lowest_level if caps else None,
    }
