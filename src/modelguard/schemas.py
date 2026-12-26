"""Strict validation for versioned model feature contracts."""
from __future__ import annotations

from typing import Any
import math


_TYPES = {
    "string": str,
    "integer": int,
    "number": (int, float),
    "boolean": bool,
    "object": dict,
    "array": list,
}


class FeatureSchemaValidationError(ValueError):
    """Raised when telemetry features violate a registered schema."""


def validate_feature_schema(schema: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(schema, dict) or set(schema) - {"type", "required", "properties", "additionalProperties"}:
        raise ValueError("schema must be an object using supported schema keywords")
    if schema.get("type") != "object":
        raise ValueError("feature schema root type must be 'object'")
    properties = schema.get("properties")
    required = schema.get("required", [])
    if not isinstance(properties, dict) or not properties:
        raise ValueError("schema properties must be a non-empty object")
    if not isinstance(required, list) or any(not isinstance(x, str) for x in required):
        raise ValueError("schema required must be a list of feature names")
    if len(required) != len(set(required)) or not set(required).issubset(properties):
        raise ValueError("schema required entries must be unique declared properties")
    if type(schema.get("additionalProperties", False)) is not bool:
        raise ValueError("additionalProperties must be boolean")
    allowed = {"type", "required", "nullable", "enum", "minimum", "maximum", "minLength", "maxLength"}
    for name, rule in properties.items():
        if not isinstance(name, str) or not name or not isinstance(rule, dict):
            raise ValueError("each feature must have a name and object rule")
        feature_type = rule.get("type")
        if set(rule) - allowed or not isinstance(feature_type, str) or feature_type not in _TYPES:
            raise ValueError(f"unsupported schema rule for feature {name!r}")
        if "required" in rule and not isinstance(rule["required"], bool):
            raise ValueError(f"required for feature {name!r} must be boolean")
        if "nullable" in rule and not isinstance(rule["nullable"], bool):
            raise ValueError(f"nullable for feature {name!r} must be boolean")
        if "enum" in rule and (not isinstance(rule["enum"], list) or not rule["enum"]):
            raise ValueError(f"enum for feature {name!r} must be a non-empty list")
        for key in ("minimum", "maximum"):
            if key in rule and (
                isinstance(rule[key], bool)
                or not isinstance(rule[key], (int, float))
                or not math.isfinite(rule[key])
            ):
                raise ValueError(f"{key} for feature {name!r} must be finite and numeric")
        for key in ("minLength", "maxLength"):
            if key in rule and (
                isinstance(rule[key], bool) or not isinstance(rule[key], int) or rule[key] < 0
            ):
                raise ValueError(f"{key} for feature {name!r} must be a non-negative integer")
        if "minimum" in rule and "maximum" in rule and rule["minimum"] > rule["maximum"]:
            raise ValueError(f"minimum exceeds maximum for feature {name!r}")
        if "minLength" in rule and "maxLength" in rule and rule["minLength"] > rule["maxLength"]:
            raise ValueError(f"minLength exceeds maxLength for feature {name!r}")
    return schema


def validate_features(features: dict[str, Any], schema: dict[str, Any]) -> None:
    validate_feature_schema(schema)
    if not isinstance(features, dict):
        raise FeatureSchemaValidationError("features must be an object")
    properties = schema["properties"]
    required = set(schema.get("required", []))
    required.update(name for name, rule in properties.items() if rule.get("required", False))
    missing = sorted(required - set(features))
    if missing:
        raise FeatureSchemaValidationError(f"missing required features: {', '.join(missing)}")
    if schema.get("additionalProperties", False) is False:
        extra = sorted(set(features) - set(properties))
        if extra:
            raise FeatureSchemaValidationError(f"unknown features: {', '.join(extra)}")
    for name, value in features.items():
        if name not in properties:
            continue
        rule = properties[name]
        if value is None:
            if rule.get("nullable", False):
                continue
            raise FeatureSchemaValidationError(f"feature {name!r} cannot be null")
        expected = _TYPES[rule["type"]]
        if rule["type"] == "integer":
            valid = isinstance(value, int) and not isinstance(value, bool)
        elif rule["type"] == "number":
            valid = isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
        else:
            valid = isinstance(value, expected)
        if not valid:
            raise FeatureSchemaValidationError(f"feature {name!r} must be {rule['type']}")
        if "enum" in rule and value not in rule["enum"]:
            raise FeatureSchemaValidationError(f"feature {name!r} is outside its allowed values")
        if rule["type"] in {"integer", "number"}:
            if "minimum" in rule and value < rule["minimum"]:
                raise FeatureSchemaValidationError(f"feature {name!r} is below its minimum")
            if "maximum" in rule and value > rule["maximum"]:
                raise FeatureSchemaValidationError(f"feature {name!r} exceeds its maximum")
        if rule["type"] == "string":
            if "minLength" in rule and len(value) < rule["minLength"]:
                raise FeatureSchemaValidationError(f"feature {name!r} is too short")
            if "maxLength" in rule and len(value) > rule["maxLength"]:
                raise FeatureSchemaValidationError(f"feature {name!r} is too long")
