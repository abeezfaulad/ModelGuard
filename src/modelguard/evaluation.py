"""Canonical, privacy-safe evaluation contracts and stable fingerprints.

This module deliberately stores only contract metadata and precomputed
fingerprints. It never needs raw feature rows or label values.
"""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from typing import Any

_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_MAX_CONTRACT_BYTES = 16 * 1024
_MAX_TEXT_LENGTH = 2048


def _text(value: Any, field: str, *, maximum: int = _MAX_TEXT_LENGTH) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string")
    normalized = unicodedata.normalize("NFC", value)
    if not normalized or len(normalized) > maximum:
        raise ValueError(f"{field} must contain between 1 and {maximum} characters")
    if any(ord(character) < 32 or 0xD800 <= ord(character) <= 0xDFFF for character in normalized):
        raise ValueError(f"{field} contains unsupported control or surrogate characters")
    return normalized


def _digest(value: Any, field: str) -> str:
    result = _text(value, field, maximum=71)
    if not _DIGEST_RE.fullmatch(result):
        raise ValueError(f"{field} must be a lowercase sha256 digest")
    return result


def canonicalize_evaluation_contract(contract: dict[str, Any]) -> dict[str, Any]:
    """Validate and return the canonical version-1 evaluation contract.

    The strict shape is intentional: adding or changing semantics requires a
    new schema version rather than silently changing an existing fingerprint.
    """
    if not isinstance(contract, dict):
        raise ValueError("evaluation contract must be an object")
    if set(contract) != {"schema_version", "task", "input", "population", "evaluation"}:
        raise ValueError("evaluation contract has missing or unsupported top-level fields")
    if type(contract["schema_version"]) is not int or contract["schema_version"] != 1:
        raise ValueError("schema_version must be integer 1")

    task = contract["task"]
    input_contract = contract["input"]
    population = contract["population"]
    evaluation = contract["evaluation"]
    for value, field, expected in (
        (task, "task", {"kind", "metric", "label_definition", "positive_label"}),
        (input_contract, "input", {"schema_fingerprint", "preprocessing_fingerprint"}),
        (population, "population", {"definition_fingerprint", "sampling_fingerprint"}),
        (evaluation, "evaluation", {"protocol_version", "exclusions_fingerprint", "aggregation"}),
    ):
        if not isinstance(value, dict) or set(value) != expected:
            raise ValueError(f"{field} has missing or unsupported fields")

    kind = _text(task["kind"], "task.kind", maximum=64)
    metric = _text(task["metric"], "task.metric", maximum=64)
    if (kind, metric) not in {("binary_classification", "accuracy"), ("regression", "mae")}:
        raise ValueError("task.kind and task.metric are not a supported comparison pair")
    label_definition = _text(task["label_definition"], "task.label_definition")
    positive_label = task["positive_label"]
    if kind == "binary_classification":
        positive_label = _text(positive_label, "task.positive_label", maximum=256)
    elif positive_label is not None:
        raise ValueError("task.positive_label must be null for regression")

    canonical = {
        "schema_version": 1,
        "task": {
            "kind": kind,
            "metric": metric,
            "label_definition": label_definition,
            "positive_label": positive_label,
        },
        "input": {
            "schema_fingerprint": _digest(input_contract["schema_fingerprint"], "input.schema_fingerprint"),
            "preprocessing_fingerprint": _digest(
                input_contract["preprocessing_fingerprint"], "input.preprocessing_fingerprint",
            ),
        },
        "population": {
            "definition_fingerprint": _digest(
                population["definition_fingerprint"], "population.definition_fingerprint",
            ),
            "sampling_fingerprint": _digest(
                population["sampling_fingerprint"], "population.sampling_fingerprint",
            ),
        },
        "evaluation": {
            "protocol_version": _text(evaluation["protocol_version"], "evaluation.protocol_version", maximum=128),
            "exclusions_fingerprint": _digest(
                evaluation["exclusions_fingerprint"], "evaluation.exclusions_fingerprint",
            ),
            "aggregation": _text(evaluation["aggregation"], "evaluation.aggregation", maximum=64),
        },
    }
    if canonical["evaluation"]["aggregation"] != "per_observation":
        raise ValueError("evaluation.aggregation must be per_observation")
    encoded = json.dumps(
        canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False,
    ).encode("utf-8")
    if len(encoded) > _MAX_CONTRACT_BYTES:
        raise ValueError("canonical evaluation contract exceeds the 16 KiB limit")
    return canonical


def evaluation_contract_fingerprint(contract: dict[str, Any]) -> str:
    """Return the stable SHA-256 fingerprint of a validated contract."""
    canonical = canonicalize_evaluation_contract(contract)
    encoded = json.dumps(
        canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False,
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def canonical_evaluation_contract_json(contract: dict[str, Any]) -> str:
    """Return canonical UTF-8 JSON suitable for immutable persistence."""
    canonical = canonicalize_evaluation_contract(contract)
    return json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)



def summarize_evaluation_contract_coverage(
    events: list[dict[str, Any]],
) -> dict[str, Any]:
    """Summarize declared contract coverage for one prediction window."""
    digest_pattern = re.compile(r"^sha256:[0-9a-f]{64}$")
    fingerprints: set[str] = set()
    unbound = 0
    invalid = 0
    for event in events:
        fingerprint = event.get("contract_fingerprint")
        if fingerprint is None:
            unbound += 1
        elif not isinstance(fingerprint, str) or not digest_pattern.fullmatch(fingerprint):
            invalid += 1
        else:
            fingerprints.add(fingerprint)
    count = len(events)
    bound = count - unbound - invalid
    if not count:
        status, reason = "insufficient_evidence", "window_has_no_predictions"
    elif unbound or invalid:
        status, reason = "incomplete", "contract_provenance_missing_or_invalid"
    elif len(fingerprints) > 1:
        status, reason = "mixed", "multiple_declared_contracts_within_window"
    else:
        status, reason = (
            "declared_contract_present_execution_unverified",
            "declared_contract_does_not_verify_pipeline_execution",
        )
    return {
        "status": status,
        "reason": reason,
        "prediction_count": count,
        "bound_count": bound,
        "unbound_count": unbound,
        "invalid_fingerprint_count": invalid,
        "coverage_ratio": bound / count if count else None,
        "fingerprints": sorted(fingerprints),
        "execution_verified": False,
    }


def assess_window_contract_comparability(
    baseline_events: list[dict[str, Any]],
    current_events: list[dict[str, Any]],
) -> dict[str, Any]:
    """Assess declared contract coverage without claiming execution verification."""
    baseline = summarize_evaluation_contract_coverage(baseline_events)
    current = summarize_evaluation_contract_coverage(current_events)
    result: dict[str, Any] = {
        "status": "insufficient_evidence",
        "reason": None,
        "execution_verified": False,
        "baseline": baseline,
        "current": current,
    }
    if not baseline_events or not current_events:
        result["reason"] = "one_or_both_windows_have_no_predictions"
        return result
    if baseline["status"] == "incomplete" or current["status"] == "incomplete":
        result["reason"] = "contract_provenance_missing_or_invalid"
        return result
    if baseline["status"] == "mixed" or current["status"] == "mixed":
        result["status"] = "incomparable"
        result["reason"] = "multiple_declared_contracts_within_a_window"
        return result
    if baseline["fingerprints"] != current["fingerprints"]:
        result["status"] = "incomparable"
        result["reason"] = "declared_evaluation_contract_fingerprints_differ"
        return result
    result["status"] = "declared_contract_match_execution_unverified"
    result["reason"] = "matching_declared_contract_does_not_verify_pipeline_execution"
    return result
