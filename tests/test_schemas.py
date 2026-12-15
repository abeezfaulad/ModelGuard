import pytest

from modelguard.schemas import FeatureSchemaValidationError, validate_feature_schema, validate_features


def test_validates_types_required_bounds_and_unknown_features():
    schema = {
        "type": "object", "required": ["amount"],
        "additionalProperties": False,
        "properties": {
            "amount": {"type": "number", "minimum": 0, "maximum": 100},
            "category": {"type": "string", "nullable": True},
        },
    }
    validate_features({"amount": 12.5, "category": None}, schema)
    for features in (
        {"amount": -1}, {"amount": 101}, {"amount": True},
        {"category": "retail"}, {"amount": 2, "extra": 1},
    ):
        with pytest.raises(FeatureSchemaValidationError):
            validate_features(features, schema)


def test_rejects_unsupported_or_malformed_schema_definitions():
    with pytest.raises(ValueError):
        validate_feature_schema({"type": "array", "properties": {}})
    with pytest.raises(ValueError):
        validate_feature_schema({
            "type": "object", "required": ["missing"],
            "properties": {"amount": {"type": "number"}},
        })
    with pytest.raises(ValueError):
        validate_feature_schema({
            "type": "object", "properties": {"x": {"type": "number", "unknown": True}},
        })


def test_non_finite_feature_numbers_are_rejected():
    schema = {"type": "object", "properties": {"x": {"type": "number"}}}
    for value in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(FeatureSchemaValidationError):
            validate_features({"x": value}, schema)


@pytest.mark.parametrize("schema", [
    {"type": "object", "properties": {"x": {"type": []}}},
    {"type": "object", "additionalProperties": 1, "properties": {"x": {"type": "string"}}},
    {"type": "object", "properties": {"x": {"type": "number", "minimum": float("nan")}}},
    {"type": "object", "properties": {"x": {"type": "string", "minLength": 1.5}}},
])
def test_rejects_malformed_schema_types_and_non_finite_bounds(schema):
    with pytest.raises(ValueError):
        validate_feature_schema(schema)
