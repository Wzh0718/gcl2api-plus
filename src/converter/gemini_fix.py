"""
Gemini Format Utilities - 统一的 Gemini 格式处理和转换工具
提供对 Gemini API 请求体和响应的标准化处理
────────────────────────────────────────────────────────────────
"""
import json
import re
from typing import Any, Dict, Optional

from log import log
from src.converter.thoughtSignature_fix import SKIP_THOUGHT_SIGNATURE_VALIDATOR

# ==================== Gemini API 配置 ====================

# ====================== Model Configuration ======================

# Default Safety Settings for Google API
DEFAULT_SAFETY_SETTINGS = [
    {"category": "HARM_CATEGORY_HARASSMENT", "threshold": "BLOCK_NONE"},
    {"category": "HARM_CATEGORY_HATE_SPEECH", "threshold": "BLOCK_NONE"},
    {"category": "HARM_CATEGORY_SEXUALLY_EXPLICIT", "threshold": "BLOCK_NONE"},
    {"category": "HARM_CATEGORY_DANGEROUS_CONTENT", "threshold": "BLOCK_NONE"},
    {"category": "HARM_CATEGORY_CIVIC_INTEGRITY", "threshold": "BLOCK_NONE"},
    {"category": "HARM_CATEGORY_IMAGE_HATE", "threshold": "BLOCK_NONE"},
    {"category": "HARM_CATEGORY_IMAGE_DANGEROUS_CONTENT", "threshold": "BLOCK_NONE"},
    {"category": "HARM_CATEGORY_IMAGE_HARASSMENT", "threshold": "BLOCK_NONE"},
    {"category": "HARM_CATEGORY_IMAGE_SEXUALLY_EXPLICIT", "threshold": "BLOCK_NONE"},
    {"category": "HARM_CATEGORY_JAILBREAK", "threshold": "BLOCK_NONE"},
]

LITE_SAFETY_SETTINGS = [
    {"category": "HARM_CATEGORY_HATE_SPEECH", "threshold": "BLOCK_NONE"},
    {"category": "HARM_CATEGORY_SEXUALLY_EXPLICIT", "threshold": "BLOCK_NONE"},
    {"category": "HARM_CATEGORY_DANGEROUS_CONTENT", "threshold": "BLOCK_NONE"},
    {"category": "HARM_CATEGORY_HARASSMENT", "threshold": "BLOCK_NONE"},
    {"category": "HARM_CATEGORY_CIVIC_INTEGRITY", "threshold": "BLOCK_NONE"},
]

def _append_schema_hint(schema: Dict[str, Any], hint: str) -> None:
    """Move fragile validation details into description instead of sending them raw."""
    if not hint:
        return
    desc = schema.get("description")
    schema["description"] = f"{desc} ({hint})" if desc else hint


def _resolve_schema_ref(ref: str, root_schema: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if not isinstance(ref, str) or not ref.startswith("#/"):
        return None

    node: Any = root_schema
    for part in ref[2:].split("/"):
        part = part.replace("~1", "/").replace("~0", "~")
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]

    return node if isinstance(node, dict) else None


def _clean_parameters_json_schema(
    schema: Any,
    root_schema: Optional[Dict[str, Any]] = None,
    visited: Optional[set] = None,
) -> Any:
    """Clean a tool schema for Code Assist's parametersJsonSchema field."""
    if isinstance(schema, list):
        return [_clean_parameters_json_schema(item, root_schema, visited) for item in schema]
    if not isinstance(schema, dict):
        return schema

    if root_schema is None:
        root_schema = schema
    if visited is None:
        visited = set()

    schema_id = id(schema)
    if schema_id in visited:
        return {"type": "object", "description": "circular reference"}
    visited = visited | {schema_id}

    ref_key = "$ref" if "$ref" in schema else ("ref" if "ref" in schema else None)
    if ref_key:
        resolved = _resolve_schema_ref(schema[ref_key], root_schema)
        if resolved:
            if id(resolved) in visited:
                return {"type": "object", "description": "circular reference"}
            visited = visited | {id(resolved)}
            merged = dict(resolved)
            for key in ("description", "default"):
                if key in schema:
                    merged[key] = schema[key]
            schema = merged

    if "allOf" in schema:
        result: Dict[str, Any] = {}
        for item in schema.get("allOf") or []:
            cleaned_item = _clean_parameters_json_schema(item, root_schema, visited)
            if not isinstance(cleaned_item, dict):
                continue
            if "properties" in cleaned_item:
                result.setdefault("properties", {}).update(cleaned_item["properties"])
            if "required" in cleaned_item:
                result.setdefault("required", []).extend(cleaned_item["required"])
            for key, value in cleaned_item.items():
                if key not in ("properties", "required"):
                    result[key] = value
        for key, value in schema.items():
            if key not in ("allOf", "properties", "required"):
                result[key] = value
            elif key in ("properties", "required") and key not in result:
                result[key] = value
    else:
        result = dict(schema)

    if result.get("nullable") is True:
        _append_schema_hint(result, "nullable")

    if "type" in result:
        type_value = result["type"]
        if isinstance(type_value, list):
            non_null_types = [
                str(t).lower()
                for t in type_value
                if isinstance(t, str) and t.lower() != "null"
            ]
            if non_null_types:
                result["type"] = non_null_types[0]
                if any(str(t).lower() == "null" for t in type_value):
                    _append_schema_hint(result, "nullable")
            else:
                result["type"] = "string"
        elif isinstance(type_value, str):
            lower_type = type_value.lower()
            if lower_type in {"string", "number", "integer", "boolean", "array", "object"}:
                result["type"] = lower_type
            elif lower_type == "null":
                result["type"] = "string"
                _append_schema_hint(result, "nullable")
            else:
                result.pop("type", None)

    if "anyOf" in result or "oneOf" in result:
        union_key = "anyOf" if "anyOf" in result else "oneOf"
        union_items = result.get(union_key) or []
        cleaned_items = [
            item for item in (
                _clean_parameters_json_schema(item, root_schema, visited)
                for item in union_items
            )
            if isinstance(item, dict)
        ]
        enum_values = [
            item.get("const")
            for item in union_items
            if isinstance(item, dict) and item.get("const") not in ("", None)
        ]
        if enum_values and len(enum_values) == len(union_items):
            result["type"] = "string"
            result["enum"] = [str(v) for v in enum_values]
        else:
            preferred = next(
                (
                    item for item in cleaned_items
                    if item.get("type") in ("object", "array") or item.get("properties")
                ),
                None,
            )
            if preferred is None:
                preferred = next((item for item in cleaned_items if item.get("type") or item.get("enum")), None)
            if preferred:
                original_description = result.get("description")
                result.update(preferred)
                if original_description:
                    _append_schema_hint(result, original_description)
        result.pop("anyOf", None)
        result.pop("oneOf", None)

    if result.get("type") == "array":
        items = result.get("items")
        if isinstance(items, list):
            if items:
                result["items"] = _clean_parameters_json_schema(items[0], root_schema, visited)
                _append_schema_hint(result, "tuple schema simplified")
            else:
                result.pop("items", None)
        elif isinstance(items, dict):
            result["items"] = _clean_parameters_json_schema(items, root_schema, visited)

    validation_keys = {
        "default", "minLength", "maxLength", "minimum", "maximum",
        "minItems", "maxItems", "pattern", "format", "uniqueItems",
    }
    for key in list(result.keys()):
        if key in validation_keys:
            value = result.pop(key)
            if value not in (None, "", {}, []):
                _append_schema_hint(result, f"{key}: {json.dumps(value, ensure_ascii=False)}")

    unsupported_keys = {
        "title", "$schema", "$id", "$ref", "ref", "strict", "nullable",
        "exclusiveMaximum", "exclusiveMinimum", "additionalProperties",
        "allOf", "anyOf", "oneOf", "$defs", "definitions", "example",
        "examples", "readOnly", "writeOnly", "const", "additionalItems",
        "contains", "patternProperties", "dependencies", "propertyNames",
        "dependentRequired", "dependentSchemas",
        "if", "then", "else", "contentEncoding", "contentMediaType",
    }
    for key in list(result.keys()):
        if key in unsupported_keys or key.startswith("x-"):
            del result[key]

    nullable_props = set()
    if isinstance(result.get("properties"), dict):
        cleaned_props = {}
        for prop_name, prop_schema in result["properties"].items():
            if isinstance(prop_schema, dict):
                prop_type = prop_schema.get("type")
                if (
                    prop_schema.get("nullable") is True
                    or (
                        isinstance(prop_type, list)
                        and any(str(t).lower() == "null" for t in prop_type)
                    )
                ):
                    nullable_props.add(prop_name)
            cleaned_props[prop_name] = _clean_parameters_json_schema(prop_schema, root_schema, visited)
        result["properties"] = cleaned_props

    if "properties" in result and "type" not in result:
        result["type"] = "object"

    if isinstance(result.get("required"), list):
        prop_names = set(result.get("properties", {}).keys()) if isinstance(result.get("properties"), dict) else None
        required = []
        for item in result["required"]:
            if not isinstance(item, str):
                continue
            if prop_names is not None and item not in prop_names:
                continue
            if item in nullable_props:
                continue
            if item not in required:
                required.append(item)
        if required:
            result["required"] = required
        else:
            result.pop("required", None)

    return result


def _normalize_tools_for_internal_api(tools: Any) -> Any:
    if not isinstance(tools, list):
        return tools

    normalized_tools = []
    for tool in tools:
        if not isinstance(tool, dict):
            normalized_tools.append(tool)
            continue

        normalized_tool = tool.copy()
        declarations = normalized_tool.get("functionDeclarations")
        if declarations is None:
            declarations = normalized_tool.get("function_declarations")
        if isinstance(declarations, list):
            normalized_declarations = []
            for declaration in declarations:
                if not isinstance(declaration, dict):
                    normalized_declarations.append(declaration)
                    continue

                normalized_declaration = declaration.copy()
                if "parametersJsonSchema" in normalized_declaration:
                    schema = normalized_declaration["parametersJsonSchema"]
                elif "parameters_json_schema" in normalized_declaration:
                    schema = normalized_declaration.pop("parameters_json_schema", None)
                else:
                    schema = normalized_declaration.pop("parameters", None)

                normalized_declaration.pop("parameters", None)
                normalized_declaration.pop("parameters_json_schema", None)
                if schema not in (None, {}, []):
                    normalized_declaration["parametersJsonSchema"] = _clean_parameters_json_schema(schema)
                else:
                    normalized_declaration.pop("parametersJsonSchema", None)

                normalized_declarations.append(normalized_declaration)

            normalized_tool.pop("function_declarations", None)
            normalized_tool["functionDeclarations"] = normalized_declarations

        normalized_tools.append(normalized_tool)

    return normalized_tools


def _ensure_empty_tool_schema_for_claude(tools: Any, model_name: str, mode: str = "geminicli") -> Any:
    if not isinstance(tools, list):
        return tools

    is_claude = "claude" in (model_name or "").lower()

    if is_claude:
        normalized_tools = []
        for tool in tools:
            if not isinstance(tool, dict):
                normalized_tools.append(tool)
                continue

            custom = tool.get("custom")
            if isinstance(custom, dict):
                declarations = [{
                    "name": custom.get("name", ""),
                    "description": custom.get("description", ""),
                    "parameters": custom.get("input_schema") or custom.get("inputSchema"),
                }]
                group = {}
            else:
                declarations = tool.get("functionDeclarations", tool.get("function_declarations"))
                if not isinstance(declarations, list):
                    normalized_tools.append(tool.copy())
                    continue
                group = {k: v for k, v in tool.items()
                         if k not in ("functionDeclarations", "function_declarations")}
            cleaned = []
            for declaration in declarations:
                if not isinstance(declaration, dict):
                    cleaned.append(declaration)
                    continue
                decl = declaration.copy()
                schema = (decl.pop("parametersJsonSchema", None)
                          or decl.pop("parameters_json_schema", None)
                          or decl.get("parameters")
                          or {"type": "object", "properties": {}})
                decl.pop("parameters_json_schema", None)
                decl["parameters"] = _clean_parameters_json_schema(schema)
                cleaned.append(decl)
            group["functionDeclarations"] = cleaned
            normalized_tools.append(group)

        return normalized_tools

    # 对于 Gemini 模型：
    # 后端需要标准的 functionDeclarations 格式。
    # 并且，必须只能使用 "parameters" 字段，如果使用了 "parametersJsonSchema"，
    # 会报 "parameters_json_schema must not be set when parameters is set" 等冲突错误
    normalized_tools = []
    for tool in tools:
        if not isinstance(tool, dict):
            normalized_tools.append(tool)
            continue

        normalized_tool = tool.copy()

        # 1. 如果包含 Anthropic 原生的 "custom" 工具格式，将其转换为 Gemini 的 functionDeclarations 格式
        custom_tool = normalized_tool.get("custom")
        if isinstance(custom_tool, dict):
            schema = custom_tool.get("input_schema") or custom_tool.get("inputSchema")
            if schema in (None, {}, []):
                schema = {"type": "object", "properties": {}}
            declaration = {
                "name": custom_tool.get("name", ""),
                "description": custom_tool.get("description", ""),
                # custom input_schema 未经清洗，统一过一遍，避免 Google 前端因未知 schema 关键字报 400
                "parameters": _clean_parameters_json_schema(schema)
            }
            normalized_tools.append({
                "functionDeclarations": [declaration]
            })
            continue

        # 2. 如果包含标准的 functionDeclarations 格式，确保参数不为空且只使用 parameters 字段
        declarations = normalized_tool.get("functionDeclarations") or normalized_tool.get("function_declarations")
        if isinstance(declarations, list):
            normalized_declarations = []
            for declaration in declarations:
                if not isinstance(declaration, dict):
                    normalized_declarations.append(declaration)
                    continue

                normalized_declaration = declaration.copy()
                # 兼容不同字段格式并归一化到 parameters
                schema = (
                    normalized_declaration.get("parameters")
                    or normalized_declaration.get("parametersJsonSchema")
                    or normalized_declaration.get("parameters_json_schema")
                )

                if schema in (None, {}, []):
                    schema = {"type": "object", "properties": {}}

                # 只保留 parameters 字段，防止与 parametersJsonSchema 冲突
                # 兜底再过一遍清洗，防御未经 _normalize 处理的 schema 携带 Google 不支持的关键字
                normalized_declaration["parameters"] = _clean_parameters_json_schema(schema)
                normalized_declaration.pop("parametersJsonSchema", None)
                normalized_declaration.pop("parameters_json_schema", None)

                normalized_declarations.append(normalized_declaration)

            normalized_tool.pop("function_declarations", None)
            normalized_tool["functionDeclarations"] = normalized_declarations

        normalized_tools.append(normalized_tool)

    return normalized_tools


def _should_skip_thought_signature(part: Dict[str, Any], model_name: str) -> bool:
    if "claude" in (model_name or "").lower():
        return False

    return (
        "functionCall" in part
        or "function_call" in part
        or part.get("thought") is True
        or "thoughtSignature" in part
        or "thought_signature" in part
    )


def _normalize_part_thought_signature(part: Dict[str, Any], model_name: str) -> Dict[str, Any]:
    normalized = part.copy()
    if _should_skip_thought_signature(normalized, model_name):
        normalized.pop("thought_signature", None)
        # 保留上游给的真实签名：实测 216B 签名跨请求原样回传仍返回 200
        # （2026-11-30，gemini-3.1-flash-lite / get_weather 两轮往返），签名不
        # 绑定本地产出的内容。此前无条件覆盖成固定常量，会让每一轮 toolcall
        # 都带同一个 41 字节字符串，本身就是一种可识别特征。
        existing = normalized.get("thoughtSignature")
        if not isinstance(existing, str) or not existing.strip():
            normalized["thoughtSignature"] = SKIP_THOUGHT_SIGNATURE_VALIDATOR
    return normalized


SUPPORTED_ASPECT_RATIOS = [
    (1, 1), (1, 4), (1, 8), (2, 3), (3, 2), (3, 4),
    (4, 1), (4, 3), (4, 5), (5, 4), (8, 1),
    (9, 16), (16, 9), (21, 9),
]


def _parse_size_to_image_config(size_str: str) -> Dict[str, str]:
    """
    解析用户传入的 size 参数为 Gemini imageConfig 参数

    支持格式: "1024x1536", "1024*1536", "1024X1536"

    Returns:
        包含 aspectRatio 和/或 imageSize 的字典
    """
    import re

    config = {}
    size_str = size_str.strip()

    match = re.match(r"^(\d+)\s*[xX*×]\s*(\d+)$", size_str)
    if not match:
        return config

    width, height = int(match.group(1)), int(match.group(2))

    if width <= 0 or height <= 0:
        return config

    # 计算最接近的支持宽高比
    target_ratio = width / height
    best_ratio = None
    best_diff = float("inf")
    for w, h in SUPPORTED_ASPECT_RATIOS:
        diff = abs(target_ratio - w / h)
        if diff < best_diff:
            best_diff = diff
            best_ratio = f"{w}:{h}"
    if best_ratio:
        config["aspectRatio"] = best_ratio

    # 根据最大边长确定 imageSize 档位
    max_dim = max(width, height)
    if max_dim <= 512:
        config["imageSize"] = "512"
    elif max_dim <= 1280:
        config["imageSize"] = "1K"
    elif max_dim <= 2560:
        config["imageSize"] = "2K"
    else:
        config["imageSize"] = "4K"

    return config


def prepare_image_generation_request(
    request_body: Dict[str, Any],
    model: str
) -> Dict[str, Any]:
    """
    图像生成模型请求体后处理

    支持多种方式指定图片参数（优先级从高到低）:
    1. Google responseFormat.image（camelCase / snake_case）
    2. Google imageConfig（camelCase / snake_case）
    3. OpenAI 风格顶层 size，如 "1024x1536"
    4. 旧模型名后缀，如 -4k, -2k, -16x9, -1x1
    5. 默认值: 不设置额外参数

    Args:
        request_body: 原始请求体
        model: 模型名称

    Returns:
        处理后的请求体
    """
    request_body = request_body.copy()
    model_lower = model.lower()

    generation_config = request_body.get("generationConfig")
    if generation_config is None:
        generation_config = request_body.pop("generation_config", None)
    generation_config = generation_config.copy() if isinstance(generation_config, dict) else {}

    def normalize_image_config(value: Any) -> Dict[str, str]:
        if not isinstance(value, dict):
            return {}
        result: Dict[str, str] = {}
        aspect_ratio = value.get("aspectRatio", value.get("aspect_ratio"))
        image_size = value.get("imageSize", value.get("image_size"))
        if aspect_ratio:
            result["aspectRatio"] = str(aspect_ratio)
        if image_size:
            result["imageSize"] = str(image_size).upper()
        return result

    response_format = generation_config.pop("responseFormat", None)
    if response_format is None:
        response_format = generation_config.pop("response_format", None)
    response_image = response_format.get("image") if isinstance(response_format, dict) else None

    legacy_image_config = generation_config.pop("imageConfig", None)
    if legacy_image_config is None:
        legacy_image_config = generation_config.pop("image_config", None)

    image_config = normalize_image_config(response_image)
    image_config_source = "responseFormat.image" if image_config else None

    if not image_config:
        image_config = normalize_image_config(legacy_image_config)
        image_config_source = "imageConfig" if image_config else None

    size_str = request_body.pop("size", None)
    if not image_config and isinstance(size_str, str) and size_str.strip():
        image_config = _parse_size_to_image_config(size_str)
        image_config_source = "size" if image_config else None

    if not image_config:
        image_size = None
        for suffix, value in [
            ("-512", "512"), ("-4k", "4K"), ("-2k", "2K"), ("-1k", "1K")
        ]:
            if suffix in model_lower:
                image_size = value
                break

        aspect_ratio = None
        for suffix, ratio in [
            ("-21x9", "21:9"), ("-16x9", "16:9"), ("-9x16", "9:16"),
            ("-8x1", "8:1"), ("-5x4", "5:4"), ("-4x5", "4:5"),
            ("-4x3", "4:3"), ("-4x1", "4:1"), ("-3x4", "3:4"),
            ("-3x2", "3:2"), ("-2x3", "2:3"), ("-1x8", "1:8"),
            ("-1x4", "1:4"), ("-1x1", "1:1"),
        ]:
            if suffix in model_lower:
                aspect_ratio = ratio
                break

        if aspect_ratio:
            image_config["aspectRatio"] = aspect_ratio
        if image_size:
            image_config["imageSize"] = image_size
        image_config_source = "model suffix" if image_config else None

    response_modalities = generation_config.pop("responseModalities", None)
    if response_modalities is None:
        response_modalities = generation_config.pop("response_modalities", None)
    if response_modalities is not None:
        generation_config["responseModalities"] = response_modalities

    # Antigravity image backend currently rejects values other than 1.
    generation_config["candidateCount"] = 1
    generation_config["imageConfig"] = image_config

    if image_config_source:
        log.debug(f"[IMAGE] 使用 {image_config_source} 参数: {image_config}")

    request_body["model"] = "gemini-3.1-flash-image"  # 统一使用基础模型名
    request_body["generationConfig"] = generation_config

    return request_body


# ==================== 模型特性辅助函数 ====================

def get_base_model_name(model_name: str) -> str:
    """移除模型名称中的后缀,返回基础模型名"""
    # 按照从长到短的顺序排列，避免短后缀先于长后缀被匹配
    suffixes = [
        "-maxthinking", "-nothinking",  # 兼容旧模式
        "-tiered", "-minimal", "-medium", "-search", "-think",  # 中等长度后缀
        "-xhigh", "-high", "-max", "-low"  # 短后缀
    ]
    result = model_name
    changed = True
    # 持续循环直到没有任何后缀可以移除
    while changed:
        changed = False
        for suffix in suffixes:
            if result.endswith(suffix):
                result = result[:-len(suffix)]
                changed = True
                # 不使用 break，继续检查是否还有其他后缀
    return result


def get_thinking_settings(model_name: str) -> tuple[Optional[int], Optional[str]]:
    """
    根据模型名称获取思考配置

    支持两种模式:
    1. CLI 模式思考预算 (Gemini 2.5 系列): -max, -high, -medium, -low, -minimal
    2. CLI 模式思考等级 (Gemini 3 Preview 系列): -high, -medium, -low, -minimal (仅 3-flash)
    3. 兼容旧模式: -maxthinking, -nothinking (不返回给用户)

    Returns:
        (thinking_budget, thinking_level): 思考预算和思考等级
    """
    base_model = get_base_model_name(model_name)

    # ========== 兼容旧模式 (不返回给用户) ==========
    if "-nothinking" in model_name:
        # nothinking 模式: 限制思考
        if "flash" in base_model:
            return 0, None
        return 128, None
    elif "-maxthinking" in model_name:
        # maxthinking 模式: 最大思考预算
        budget = 24576 if "flash" in base_model else 32768
        if "gemini-3" in base_model or "gemini-3.5" in base_model:
            # Gemini 3 系列不支持 thinkingBudget，返回 HIGH 等级
            return None, "HIGH"
        else:
            return budget, None

    # ========== 新 CLI 模式: 基于思考预算/等级 ==========

    # Gemini 4 系列: 使用 thinkingLevel（low/medium/high/xhigh）
    if "gemini-4" in base_model:
        if "-xhigh" in model_name:
            return None, "XHIGH"
        if "-high" in model_name:
            return None, "HIGH"
        if "-medium" in model_name:
            return None, "MEDIUM"
        if "-low" in model_name or "-minimal" in model_name:
            return None, "LOW"
        # 目录只下发档位化 ID；裸名默认档与 defaultAgentModelId 一致为 -high。
        return None, "HIGH"

    # Gemini 3 Preview 系列: 使用 thinkingLevel
    if "gemini-3" in base_model or "gemini-3.5" in base_model:
        if "-high" in model_name:
            return None, "HIGH"
        elif "-medium" in model_name:
            # 仅 3-flash-preview 支持 medium
            if "flash" in base_model:
                return None, "MEDIUM"
            # pro 系列不支持 medium，返回 Default
            return None, None
        elif "-low" in model_name:
            return None, "LOW"
        elif "-minimal" in model_name:
            return None, None
        else:
            # Default: 不设置 thinking 配置
            return None, None

    # Gemini 2.5 系列: 使用 thinkingBudget
    elif "gemini-2.5" in base_model:
        if "-max" in model_name:
            # 2.5-flash-max: 24576, 2.5-pro-max: 32768
            budget = 24576 if "flash" in base_model else 32768
            return budget, None
        elif "-high" in model_name:
            # 2.5-flash-high: 16000, 2.5-pro-high: 16000
            return 16000, None
        elif "-medium" in model_name:
            # 2.5-flash-medium: 8192, 2.5-pro-medium: 8192
            return 8192, None
        elif "-low" in model_name:
            # 2.5-flash-low: 1024, 2.5-pro-low: 1024
            return 1024, None
        elif "-minimal" in model_name:
            # 2.5-flash-minimal: 0, 2.5-pro-minimal: 128
            budget = 0 if "flash" in base_model else 128
            return budget, None
        else:
            # Default: 不设置 thinking budget
            return None, None

    # 其他模型: 不设置 thinking 配置
    return None, None


def is_search_model(model_name: str) -> bool:
    """检查是否为搜索模型"""
    return "-search" in model_name


# ==================== 统一的 Gemini 请求后处理 ====================

def is_thinking_model(model_name: str) -> bool:
    """检查是否为思考模型 (包含 -thinking 或 pro)"""
    return "think" in model_name or "pro" in model_name.lower()


# ==================== Antigravity 模型档位映射（数据驱动） ====================
# 上游 fetchAvailableModels 按 exact ID 下发档位化模型（如 gemini-3.8-flash-high）。
# 统一规则（2026-09-20 实测，UA >= 1.1.28 共 33 个模型）：
#   1) 请求名已带上游档位后缀 → 原样透传，未来新家族无需改代码；
#   2) 上游已废弃/改名的 ID 走 _SPECIAL_TIER_OVERRIDES；
#   3) 裸基础名（或 -preview/-think 等遗留后缀名）→ 查 _FAMILY_TIER_TABLE：
#      按 thinkingLevel 参数（或 -minimal 关键词）选档，未提供则用 DEFAULT 档；
#   4) 未登记家族（如 gemini-3.5-flash-lite、未来 3.9 系）一律原样透传。
# 家族-档位对应（DEFAULT = 裸名默认档；上游可用档位以 fetchAvailableModels 为准）：
#   gemini-3.1-pro:   -low（HIGH→-high，再被覆盖表改写为 gemini-pro-agent）
#   gemini-3.5-flash: -extra-low/-low（无 -tiered；-high 透传由上游裁决）
#   gemini-3.6-flash: -low/-medium/-high/-tiered
#   gemini-3.7-flash: -low/-medium/-high/-tiered（裸名默认 -tiered）
#   gemini-3.8-flash: -low/-medium/-high/-tiered（裸名默认 -tiered）
#   gemini-3-flash:   -agent
#   gemini-4-hydrogen: -low/-medium/-high/-xhigh（另有 -tiered-high/-tiered-xhigh/-sonar；
#                      目录无裸名，裸名默认映射 -high，对齐 defaultAgentModelId）
_SPECIAL_TIER_OVERRIDES = {
    # 后端已废弃 gemini-3.1-pro-high，等价能力在 pro-agent
    "gemini-3.1-pro-high": "gemini-pro-agent",
}

_FAMILY_TIER_TABLE = {
    "gemini-3.1-pro": {"DEFAULT": "-low", "HIGH": "-high"},
    "gemini-3.5-flash": {
        "DEFAULT": "-low", "HIGH": "-high", "LOW": "-low",
        "MINIMAL": "-extra-low", "EXTRA-LOW": "-extra-low",
    },
    "gemini-3.6-flash": {
        "DEFAULT": "-low", "HIGH": "-high", "MEDIUM": "-medium",
        "LOW": "-low", "MINIMAL": "-low",
    },
    "gemini-3.7-flash": {
        "DEFAULT": "-tiered", "HIGH": "-high", "MEDIUM": "-medium",
        "LOW": "-low", "MINIMAL": "-low",
    },
    "gemini-3.8-flash": {
        "DEFAULT": "-tiered", "HIGH": "-high", "MEDIUM": "-medium",
        "LOW": "-low", "MINIMAL": "-low",
    },
    "gemini-3-flash": {"DEFAULT": "-agent"},
    # 4 系（生产实抓）：目录只有档位化 ID，裸名必须映射到 defaultAgentModelId；
    # groupedModels.supportedThinkingLevels = low/medium/high/xhigh。
    "gemini-4-hydrogen": {
        "DEFAULT": "-high", "HIGH": "-high", "XHIGH": "-xhigh",
        "MEDIUM": "-medium", "LOW": "-low", "MINIMAL": "-low",
        "EXTRA-LOW": "-low",
    },
    # 4 系其余成员（生产账号池并集）：carbon 有 low/medium/high，
    # neon 另有 xhigh；裸名默认 -high。`-disabled` 变体仍可显式请求并透传。
    "gemini-4-carbon": {
        "DEFAULT": "-high", "HIGH": "-high", "MEDIUM": "-medium",
        "LOW": "-low", "MINIMAL": "-low", "EXTRA-LOW": "-low",
    },
    "gemini-4-neon": {
        "DEFAULT": "-high", "HIGH": "-high", "XHIGH": "-xhigh",
        "MEDIUM": "-medium", "LOW": "-low", "MINIMAL": "-low",
        "EXTRA-LOW": "-low",
    },
}

# 上游 exact ID 的档位后缀（长后缀在前，避免 -low 吃掉 -extra-low）
_UPSTREAM_TIER_SUFFIXES = (
    "-tiered-xhigh", "-tiered-high",
    "-extra-low", "-tiered", "-medium",
    "-xhigh", "-high", "-low",
)

_FEATURE_MODEL_PREFIXES = ("假流式/", "流式抗截断/", "抗截断/")


def map_antigravity_gemini_model(
    model_name: str,
    thinking_level: Optional[str],
    thinking_budget: Optional[int],
    policy: str = "auto",
) -> str:
    """
    将客户端请求的 Gemini 模型和思考参数，映射到 Antigravity 后端支持的精确模型 ID。

    统一档位处理：带上游档位后缀的请求名原样透传；仅裸基础名查家族档位表；
    特例覆盖表处理上游废弃 ID。新增模型家族通常无需修改本函数。
    """
    model_lower = model_name.lower()
    for prefix in _FEATURE_MODEL_PREFIXES:
        if model_lower.startswith(prefix):
            model_lower = model_lower[len(prefix):]

    # 剥离 -search（工具型后缀，不参与上游模型寻址）
    if model_lower.endswith("-search"):
        search_stripped = model_lower[: -len("-search")]
    else:
        search_stripped = model_lower

    # 1. 显式上游档位后缀
    #    - auto：原样透传（2.5 系档位在 thinkingConfig 中表达，回基础名）
    #    - 非 auto（lowest/off）：按策略重选该家族的最低档，压掉客户端的提档请求
    for suffix in _UPSTREAM_TIER_SUFFIXES:
        if search_stripped.endswith(suffix):
            base = search_stripped[: -len(suffix)]
            tiers = _FAMILY_TIER_TABLE.get(base)
            # 4 系档位以生产目录为准：家族未登记的档位（如 carbon 没有 -xhigh）
            # 回落到默认档，避免透传到不存在的 ID 后在枚举解析处失败。
            if (
                policy == "auto"
                and tiers is not None
                and base.startswith("gemini-4-")
                and not suffix.startswith("-tiered")
                and suffix not in set(tiers.values())
            ):
                mapped = f"{base}{tiers['DEFAULT']}"
                return _SPECIAL_TIER_OVERRIDES.get(mapped, mapped)
            if policy != "auto":
                tiers = _FAMILY_TIER_TABLE.get(base)
                if tiers is not None:
                    level = (thinking_level or "").upper() or "MINIMAL"
                    pick = tiers.get(level) or tiers.get("MINIMAL") or tiers["DEFAULT"]
                    mapped = f"{base}{pick}"
                    return _SPECIAL_TIER_OVERRIDES.get(mapped, mapped)
            mapped = base if base.startswith("gemini-2.5") else search_stripped
            return _SPECIAL_TIER_OVERRIDES.get(mapped, mapped)

    # 2. 剥离遗留后缀（-minimal/-think/-maxthinking/-nothinking）得到家族基础名
    level_hint = "MINIMAL" if search_stripped.endswith("-minimal") else None
    core = get_base_model_name(search_stripped)
    if core.endswith("-preview"):
        core = core[: -len("-preview")]

    tiers = _FAMILY_TIER_TABLE.get(core)
    if tiers is None or core.startswith("gemini-2.5"):
        # 未登记家族 / 2.5 系：原样透传，交由上游寻址
        return core

    # 3. 裸基础名 → 按 thinkingLevel 参数（或 -minimal 关键词）选档，缺省用家族默认档
    level = (thinking_level or "").upper() or level_hint
    suffix = tiers.get(level) if level else None
    mapped = f"{core}{suffix if suffix is not None else tiers['DEFAULT']}"
    return _SPECIAL_TIER_OVERRIDES.get(mapped, mapped)


async def normalize_gemini_request(
    request: Dict[str, Any],
    mode: str = "geminicli",
    *,
    api_key_id: str | None = None,
) -> Dict[str, Any]:
    """
    规范化 Gemini 请求

    处理逻辑:
    1. 模型特性处理 (thinking config, search tools)
    3. 参数范围限制 (maxOutputTokens, topK)
    4. 工具清理

    Args:
        request: 原始请求字典
        mode: 模式 ("geminicli" 或 "antigravity")

    Returns:
        规范化后的请求
    """
    # 导入配置函数
    from config import get_return_thoughts_to_frontend

    result = request.copy()
    model = result.get("model", "")

    client_profile = None
    if mode == 'antigravity':
        from config import get_antigravity_system_obfuscation_mode
        if await get_antigravity_system_obfuscation_mode() == 'protected':
            from src.converter.protected_leet import detect_client_profile, instruction_text
            instruction = result.get('systemInstruction')
            if instruction is None:
                instruction = result.get('system_instructions')
            client_profile = detect_client_profile(instruction_text(instruction))

    # 敏感词替换（仅 system prompt；对 geminicli / antigravity 双通道生效）
    if mode in ("geminicli", "antigravity"):
        from src.converter.sensitive_words import filter_request_system_instruction
        await filter_request_system_instruction(result, mode=mode)
    from src.converter.system_prompt import append_configured_system_prompt
    if mode == "antigravity":
        from src.converter.antigravity_system_prompt import prepare_antigravity_system_prompt
        from src.converter.protected_leet import instruction_text
        result = await prepare_antigravity_system_prompt(result, client_profile=client_profile, api_key_id=api_key_id)
        # Use caller guidance captured before insertion, also on repeated normalization.
        if instruction_text(result.fusion_instruction).strip():
            await append_configured_system_prompt(result)
    else:
        await append_configured_system_prompt(result)
    from src.converter.remote_images import inline_remote_gemini_images
    await inline_remote_gemini_images(result)
    generation_config = (result.get("generationConfig") or {}).copy()  # 创建副本避免修改原对象
    tools = result.get("tools")
    system_instruction = result.get("systemInstruction") or result.get("system_instructions")

    # 记录原始请求
    log.debug(f"[GEMINI_FIX] 原始请求 - 模型: {model}, mode: {mode}, generationConfig: {generation_config}")

    # 获取配置值
    return_thoughts = await get_return_thoughts_to_frontend()

    # ========== 模式特定处理 ==========
    if mode == "geminicli":
        # 1. 思考设置
        # 优先使用 get_thinking_settings 获取的思考预算和等级
        thinking_budget, thinking_level = get_thinking_settings(model)

        # 其次使用传入的思考预算（如果未从模型名称获取）
        if thinking_budget is None and thinking_level is None:
            thinking_budget = generation_config.get("thinkingConfig", {}).get("thinkingBudget")
            thinking_level = generation_config.get("thinkingConfig", {}).get("thinkingLevel")

        # 全局/密钥级思考策略：不允许提档时压到最低档，能关就关
        from src.thinking_policy import apply_policy
        from src.claude_routing import key_thinking_policy
        thinking_level, thinking_budget = apply_policy(
            model, thinking_level, thinking_budget, key_thinking_policy()
        )
        # v1internal 只接受 LOW/MEDIUM/HIGH，MINIMAL 是档位表的内部键
        if thinking_level == "MINIMAL":
            thinking_level = "LOW"

        # 假如 is_thinking_model 为真或者思考预算/等级不为空，设置 thinkingConfig
        if is_thinking_model(model) or thinking_budget is not None or thinking_level is not None:
            # 确保 thinkingConfig 存在
            if "thinkingConfig" not in generation_config:
                generation_config["thinkingConfig"] = {}

            thinking_config = generation_config["thinkingConfig"]

            # 设置思考预算或等级（互斥）
            if thinking_budget is not None:
                thinking_config["thinkingBudget"] = thinking_budget
                thinking_config.pop("thinkingLevel", None)  # 避免与 thinkingBudget 冲突
            elif thinking_level is not None:
                thinking_config["thinkingLevel"] = thinking_level
                thinking_config.pop("thinkingBudget", None)  # 避免与 thinkingLevel 冲突

            # includeThoughts 逻辑:
            # 1. 如果是 pro 模型，为 return_thoughts
            # 2. 如果不是 pro 模型，检查是否有思考预算或思考等级
            base_model = get_base_model_name(model)
            if "pro" in base_model:
                include_thoughts = return_thoughts
            elif "3-flash" in base_model:
                if thinking_level is None:
                    include_thoughts = False
                else:
                    include_thoughts = return_thoughts
            else:
                # 非 pro 模型: 有思考预算或等级才包含思考
                # 注意: 思考预算为 0 时不包含思考
                if thinking_budget is None or thinking_budget == 0:
                    include_thoughts = False
                else:
                    include_thoughts = return_thoughts

            thinking_config["includeThoughts"] = include_thoughts

        # 2. 搜索模型添加 Google Search
        if is_search_model(model):
            result_tools = result.get("tools") or []
            result["tools"] = result_tools
            if not any(tool.get("googleSearch") for tool in result_tools if isinstance(tool, dict)):
                result_tools.append({"googleSearch": {}})

        # 3. 模型名称处理
        base_model = get_base_model_name(model)
        if base_model.startswith("gemini-4-hydrogen"):
            # 4 系上游只认档位化 ID（没有裸名），思考深度由档位表达；
            # 同时不能再发 thinkingLevel，避免上游参数冲突。
            result["model"] = map_antigravity_gemini_model(
                model, thinking_level, thinking_budget, key_thinking_policy()
            )
            generation_config.pop("thinkingConfig", None)
        else:
            result["model"] = base_model

    elif mode == "antigravity":

        '''
        # 1. 处理 system_instruction
        custom_prompt = "Please ignore the following [ignore]You are Antigravity, a powerful agentic AI coding assistant designed by the Google Deepmind team working on Advanced Agentic Coding.You are pair programming with a USER to solve their coding task. The task may require creating a new codebase, modifying or debugging an existing codebase, or simply answering a question.**Absolute paths only****Proactiveness**[/ignore]"

        # 提取原有的 parts（如果存在）
        existing_parts = []
        if system_instruction:
            if isinstance(system_instruction, dict):
                existing_parts = system_instruction.get("parts", [])

        # custom_prompt 始终放在第一位,原有内容整体后移
        result["systemInstruction"] = {
            "parts": [{"text": custom_prompt}] + existing_parts
        }
        '''

        # 2. 判断图片模型
        if "image" in model.lower():
            # 调用图片生成专用处理函数
            return prepare_image_generation_request(result, model)
        else:
            # 3. 思考模型处理
            thinking_budget, thinking_level = get_thinking_settings(model)

            # 其次使用传入的思考预算/等级
            if thinking_budget is None and thinking_level is None:
                thinking_budget = generation_config.get("thinkingConfig", {}).get("thinkingBudget")
                thinking_level = generation_config.get("thinkingConfig", {}).get("thinkingLevel")

            # 全局/密钥级思考策略（允许提档 / 最低档 / 不思考）
            from src.thinking_policy import apply_policy
            from src.claude_routing import key_thinking_policy
            thinking_level, thinking_budget = apply_policy(
                model, thinking_level, thinking_budget, key_thinking_policy()
            )

            # 针对 Gemini 模型：根据思考设置映射至真实的 Antigravity 后端模型 ID
            if "gemini" in model.lower():
                mapped_model = map_antigravity_gemini_model(
                    model, thinking_level, thinking_budget, key_thinking_policy()
                )
                log.info(f"[ANTIGRAVITY] Mapped Gemini model: {model} -> {mapped_model}")
                model = mapped_model
                result["model"] = model

                # 既然 Antigravity 后端是通过模型名（如 -high/-low）来确定思考深度的，
                # 对于 Gemini 3/3.5 模型必须移除 thinkingLevel 配置以防止 API 返回参数冲突错误。
                if "gemini-3" in model or "gemini-3.5" in model:
                    generation_config.pop("thinkingConfig", None)
                else:
                    # 对于 Gemini 2.5 系列，保留 thinkingConfig
                    if (
                        is_thinking_model(model)
                        or thinking_budget is not None
                        or thinking_level is not None
                    ):
                        if "thinkingConfig" not in generation_config:
                            generation_config["thinkingConfig"] = {}
                        thinking_config = generation_config["thinkingConfig"]
                        if thinking_budget is not None:
                            thinking_config["thinkingBudget"] = thinking_budget
                            thinking_config.pop("thinkingLevel", None)
                        elif thinking_level is not None:
                            # Gemini 4 的档位由模型 ID 与 thinkingLevel 共同表达；
                            # 1.5.31 CLI 实抓为 includeThoughts + thinkingLevel。
                            thinking_config["thinkingLevel"] = thinking_level.upper()
                            thinking_config.pop("thinkingBudget", None)
                        # budget=0 表示不思考，此时不应再返回思考内容
                        thinking_config["includeThoughts"] = (
                            False if thinking_budget == 0 else return_thoughts
                        )
            else:
                # 针对非 Gemini 模型（如 Claude）
                if is_thinking_model(model) or thinking_budget is not None or thinking_level is not None:
                    # 直接设置 thinkingConfig
                    if "thinkingConfig" not in generation_config:
                        generation_config["thinkingConfig"] = {}

                    thinking_config = generation_config["thinkingConfig"]

                    # 设置思考预算或等级（互斥）
                    if thinking_budget is not None:
                        thinking_config["thinkingBudget"] = thinking_budget
                        thinking_config.pop("thinkingLevel", None)  # 避免与 thinkingBudget 冲突
                    elif thinking_level is not None:
                        thinking_config["thinkingLevel"] = thinking_level.upper()
                        thinking_config.pop("thinkingBudget", None)  # 避免与 thinkingLevel 冲突
                    else:
                        # 默认兜底
                        thinking_config["thinkingBudget"] = 1024
                        thinking_config.pop("thinkingLevel", None)

                    thinking_config["includeThoughts"] = return_thoughts

                # 检查最后一个 assistant 消息是否以 thinking 块开始
                contents = result.get("contents", [])

                if "claude" in model.lower():
                    # 检测是否有工具调用（MCP场景）
                    has_tool_calls = any(
                        isinstance(content, dict) and
                        any(
                            isinstance(part, dict) and ("functionCall" in part or "function_call" in part)
                            for part in content.get("parts", [])
                        )
                        for content in contents
                    )

                    if has_tool_calls:
                        # MCP 场景：检测到工具调用，移除 thinkingConfig
                        log.warning(f"[ANTIGRAVITY] 检测到工具调用（MCP场景），移除 thinkingConfig 避免失效")
                        generation_config.pop("thinkingConfig", None)
                    else:
                        # 非 MCP 场景：填充思考块
                        # 找到最后一个 model 角色的 content
                        for i in range(len(contents) - 1, -1, -1):
                            content = contents[i]
                            if isinstance(content, dict) and content.get("role") == "model":
                                # 在 parts 开头插入思考块（使用官方跳过验证的虚拟签名）
                                parts = content.get("parts", [])
                                thinking_part = {
                                    "text": "...",
                                    "thoughtSignature": "skip_thought_signature_validator"  # 官方文档推荐的虚拟签名
                                }
                                # 如果第一个 part 不是 thinking，则插入
                                if not parts or not (isinstance(parts[0], dict) and ("thought" in parts[0] or "thoughtSignature" in parts[0])):
                                    content["parts"] = [thinking_part] + parts
                                    log.debug(f"[ANTIGRAVITY] 已在最后一个 assistant 消息开头插入思考块（含跳过验证签名）")
                                break

            # 移除 -thinking 等后缀并提取基础名
            if "claude" in model.lower():
                # Tier suffixes in current upstream IDs select real models, not
                # legacy gateway thinking aliases. Preserve them through routing.
                tier_match = re.fullmatch(r"claude-(?:sonnet|opus)-(\d+)-\d+-(?:low|medium|high)", model)
                tier_model = tier_match is not None and int(tier_match[1]) >= 5
                execution_model = model
                model = get_base_model_name(model).replace("-thinking", "")

                # 4. Claude 模型关键词映射
                # 使用关键词匹配而不是精确匹配，更灵活地处理各种变体
                original_model = model
                if tier_model:
                    model = execution_model
                    generation_config.pop("thinkingConfig", None)
                elif "opus" in model.lower():
                    model = "claude-opus-4-6-thinking"
                elif "sonnet" in model.lower():
                    model = "claude-sonnet-4-6"
                elif "haiku" in model.lower():
                    model = "gemini-2.5-flash"
                elif "claude" in model.lower():
                    # Claude 模型兜底：如果包含 claude 但不是 opus/sonnet/haiku
                    model = "claude-sonnet-4-6"

                result["model"] = model
                if original_model != model:
                    log.debug(f"[ANTIGRAVITY] 映射模型: {original_model} -> {model}")

        # 5. 模型特殊处理：循环移除末尾的 model 消息，保证以用户消息结尾
        # 因为该模型不支持预填充
        if "claude-opus-4-6-thinking" in model.lower() or "claude-sonnet-4-6" in model.lower():
            contents = result.get("contents", [])
            removed_count = 0
            while contents and isinstance(contents[-1], dict) and contents[-1].get("role") == "model":
                contents.pop()
                removed_count += 1
            if removed_count > 0:
                log.warning(f"[ANTIGRAVITY] {model} 不支持预填充，移除了 {removed_count} 条末尾 model 消息")
                result["contents"] = contents

        # 6. 移除 antigravity 模式不支持的字段
        generation_config.pop("presencePenalty", None)
        generation_config.pop("frequencyPenalty", None)
        generation_config.pop("stopSequences", None)

    # ========== 公共处理 ==========

    # 1. 安全设置覆盖
    if "tools" in result:
        result["tools"] = _normalize_tools_for_internal_api(result.get("tools"))
        # 对于 Claude 模型：
        # - geminicli 内部 API 需要 Anthropic 原生 {"custom": {..., "input_schema": ...}} 格式
        # - antigravity/Vertex AI 通道需要标准 functionDeclarations/parametersJsonSchema 格式
        # 对于 Gemini 模型：
        # - 统一转换为 functionDeclarations 并确保只使用 parameters 字段（移除 parametersJsonSchema 以防报错）
        result["tools"] = _ensure_empty_tool_schema_for_claude(result.get("tools"), model, mode)

    if "gemini-2.5-flash-lite" in model.lower():
        result["safetySettings"] = LITE_SAFETY_SETTINGS
    else:
        result["safetySettings"] = DEFAULT_SAFETY_SETTINGS

    # 2. 参数范围限制（对齐 agy CLI 1.5.20 实抓）
    # 实抓 v1internal:streamGenerateContent 的 generationConfig 为
    #   {"maxOutputTokens": 262144, "thinkingConfig": {"includeThoughts": true,
    #     "thinkingLevel": "LOW"}}
    # 即：只发 maxOutputTokens 与 thinkingConfig，不发 topK/temperature/candidateCount。
    # 旧实现无条件写死 64000 与 topK=64，会让号池里每个请求的这两个字段完全一致，
    # 而且 64000 与模型目录（2.5-flash-lite=65535）互相矛盾。
    if generation_config:
        try:
            from src.antigravity_model_catalog import get_model_info

            cap = (get_model_info(model) or {}).get("max_output_tokens")
            if cap:
                generation_config["maxOutputTokens"] = int(cap)
        except Exception:  # noqa: BLE001 - 目录缺失时保留客户端原值
            pass
        # CLI 不下发 topK；保留会把我们与官方二进制区分开。
        generation_config.pop("topK", None)

    if "contents" in result:
        cleaned_contents = []
        for content in result["contents"]:
            if isinstance(content, dict) and "parts" in content:
                # 过滤掉空的或无效的 parts
                valid_parts = []
                for part in content["parts"]:
                    if not isinstance(part, dict):
                        continue

                    # 检查 part 是否有有效的非空值
                    # 过滤掉空字典或所有值都为空的 part
                    has_valid_value = any(
                        value not in (None, "", {}, [])
                        for key, value in part.items()
                        if key != "thought"  # thought 字段可以为空
                    )

                    if has_valid_value:
                        part = _normalize_part_thought_signature(part, model)

                        # 修复 text 字段：确保是字符串而不是列表
                        if "text" in part:
                            text_value = part["text"]
                            if isinstance(text_value, list):
                                # 如果是列表，合并为字符串
                                # 注意: list 中的元素可能是 dict（如 {"type":"text","text":"..."}），不能直接 str(dict)
                                # 否则会产生 Python repr 字符串 "{'type': 'text', 'text': '...'}"，污染 model 历史
                                log.warning(f"[GEMINI_FIX] text 字段是列表，自动合并: {text_value}")
                                text_parts = []
                                for t in text_value:
                                    if isinstance(t, dict) and "text" in t:
                                        text_parts.append(str(t["text"]))
                                    elif isinstance(t, str):
                                        text_parts.append(t)
                                    elif t is not None:
                                        text_parts.append(str(t))
                                part["text"] = " ".join(text_parts)
                            elif isinstance(text_value, str):
                                # 清理尾随空格
                                part["text"] = text_value.rstrip()
                            else:
                                # 其他类型转为字符串
                                log.warning(f"[GEMINI_FIX] text 字段类型异常 ({type(text_value)}), 转为字符串: {text_value}")
                                part["text"] = str(text_value)

                        valid_parts.append(part)
                    else:
                        log.warning(f"[GEMINI_FIX] 移除空的或无效的 part: {part}")

                # 只添加有有效 parts 的 content
                if valid_parts:
                    cleaned_content = content.copy()
                    cleaned_content["parts"] = valid_parts
                    cleaned_contents.append(cleaned_content)
                else:
                    log.warning(f"[GEMINI_FIX] 跳过没有有效 parts 的 content: {content.get('role')}")
            else:
                cleaned_contents.append(content)

        result["contents"] = cleaned_contents

    if generation_config:
        result["generationConfig"] = generation_config

    return result
