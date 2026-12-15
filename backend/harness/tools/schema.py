"""Lightweight JSON Schema argument validation for dynamic and MCP tools."""
from __future__ import annotations

from math import isfinite
from typing import Any

from core.errors import ValidationError


def validate_schema_arguments(schema: dict[str, Any], args: dict[str, Any], tool_name: str) -> None:
    """Validate `args` against a JSON Schema object definition."""
    if not isinstance(schema, dict):
        return
    properties = schema.get("properties")
    if isinstance(properties, dict) and schema.get("additionalProperties") is False:
        unknown = sorted(set(args) - set(properties))
        if unknown:
            accepted = sorted(properties)
            raise ValidationError(f"{tool_name} 不接受参数 {unknown}，可用参数：{accepted}")

    required = schema.get("required")
    if isinstance(required, list):
        missing = [k for k in required if k not in args]
        if missing:
            raise ValidationError(f"{tool_name} 缺少必填参数：{missing}")

    if isinstance(properties, dict):
        for key, value in args.items():
            sub = properties.get(key)
            if isinstance(sub, dict):
                _validate_value(sub, value, f"{tool_name}.{key}")


def _validate_value(schema: dict[str, Any], value: Any, path: str) -> None:
    if "enum" in schema and isinstance(schema["enum"], list):
        if value not in schema["enum"]:
            raise ValidationError(f"{path} 必须是 {schema['enum']} 之一")

    expected = schema.get("type")
    if isinstance(expected, list):
        if value is None and "null" in expected:
            return
        if not any(_matches_type(t, value) for t in expected if isinstance(t, str)):
            raise ValidationError(f"{path} 类型错误，期望 {expected}")
        return

    if isinstance(expected, str):
        if not _matches_type(expected, value):
            raise ValidationError(f"{path} 类型错误，期望 {expected}，收到 {type(value).__name__}")

    if isinstance(value, str):
        if "minLength" in schema and len(value) < int(schema["minLength"]):
            raise ValidationError(f"{path} 长度不能小于 {schema['minLength']}")
        if "maxLength" in schema and len(value) > int(schema["maxLength"]):
            raise ValidationError(f"{path} 长度不能超过 {schema['maxLength']}")
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        if not isfinite(value):
            raise ValidationError(f"{path} 必须是有限数字")
        if "minimum" in schema and value < schema["minimum"]:
            raise ValidationError(f"{path} 不能小于 {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            raise ValidationError(f"{path} 不能大于 {schema['maximum']}")
    elif isinstance(value, list):
        if "minItems" in schema and len(value) < int(schema["minItems"]):
            raise ValidationError(f"{path} 元素数量不能少于 {schema['minItems']}")
        if "maxItems" in schema and len(value) > int(schema["maxItems"]):
            raise ValidationError(f"{path} 元素数量不能超过 {schema['maxItems']}")
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for i, item in enumerate(value):
                _validate_value(item_schema, item, f"{path}[{i}]")
    elif isinstance(value, dict):
        validate_schema_arguments(schema, value, path)


def _matches_type(expected: str, value: Any) -> bool:
    if expected == "string":
        return isinstance(value, str)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "array":
        return isinstance(value, list)
    if expected == "object":
        return isinstance(value, dict)
    if expected == "null":
        return value is None
    return True
