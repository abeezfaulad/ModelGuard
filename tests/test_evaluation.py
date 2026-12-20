import copy

import pytest

from modelguard.evaluation import (
    canonical_evaluation_contract_json,
    canonicalize_evaluation_contract,
    evaluation_contract_fingerprint,
)


def contract():
    return {
        "schema_version": 1,
        "task": {
            "kind": "binary_classification",
            "metric": "accuracy",
            "label_definition": "fraud confirmed within 30 days",
            "positive_label": "1",
        },
        "input": {
            "schema_fingerprint": "sha256:" + "1" * 64,
            "preprocessing_fingerprint": "sha256:" + "2" * 64,
        },
        "population": {
            "definition_fingerprint": "sha256:" + "3" * 64,
            "sampling_fingerprint": "sha256:" + "4" * 64,
        },
        "evaluation": {
            "protocol_version": "v1",
            "exclusions_fingerprint": "sha256:" + "5" * 64,
            "aggregation": "per_observation",
        },
    }


def test_fingerprint_is_stable_across_mapping_order():
    first = contract()
    second = {
        "evaluation": first["evaluation"],
        "population": first["population"],
        "input": first["input"],
        "task": first["task"],
        "schema_version": first["schema_version"],
    }
    assert evaluation_contract_fingerprint(first) == evaluation_contract_fingerprint(second)
    assert canonical_evaluation_contract_json(first) == canonical_evaluation_contract_json(second)


def test_canonicalization_normalizes_unicode_without_mutating_input():
    value = contract()
    value["task"]["label_definition"] = "cafe\u0301"
    original = copy.deepcopy(value)
    canonical = canonicalize_evaluation_contract(value)
    assert canonical["task"]["label_definition"] == "café"
    assert value == original


def test_fingerprint_changes_when_population_or_protocol_changes():
    baseline = evaluation_contract_fingerprint(contract())
    changed_population = contract()
    changed_population["population"]["definition_fingerprint"] = "sha256:" + "6" * 64
    changed_protocol = contract()
    changed_protocol["evaluation"]["protocol_version"] = "v2"
    assert evaluation_contract_fingerprint(changed_population) != baseline
    assert evaluation_contract_fingerprint(changed_protocol) != baseline


@pytest.mark.parametrize("mutation", [
    lambda value: value.update(extra="not-allowed"),
    lambda value: value.update(schema_version=True),
    lambda value: value["input"].update(schema_fingerprint="sha256:ABC"),
    lambda value: value["task"].update(metric="f1"),
    lambda value: value["evaluation"].update(aggregation="pre_aggregated"),
    lambda value: value["task"].update(label_definition=""),
    lambda value: value["population"].update(sampling_fingerprint="not-a-digest"),
])
def test_invalid_contracts_are_rejected(mutation):
    value = contract()
    mutation(value)
    with pytest.raises(ValueError):
        canonicalize_evaluation_contract(value)


def test_regression_contract_requires_null_positive_label():
    value = contract()
    value["task"].update(kind="regression", metric="mae", positive_label=None)
    assert canonicalize_evaluation_contract(value)["task"]["kind"] == "regression"
    value["task"]["positive_label"] = "1"
    with pytest.raises(ValueError, match="positive_label"):
        canonicalize_evaluation_contract(value)


def test_control_characters_and_surrogates_are_rejected():
    value = contract()
    value["evaluation"]["protocol_version"] = "v1\nforged"
    with pytest.raises(ValueError, match="control"):
        canonicalize_evaluation_contract(value)


def test_fingerprint_has_explicit_algorithm_prefix():
    assert evaluation_contract_fingerprint(contract()).startswith("sha256:")
