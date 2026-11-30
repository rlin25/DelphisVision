"""Classifier output vs contracts/classifier.schema.json, and enums shared across contracts.

Every example_output in seed/golden-cases.json must validate (those recorded answers feed the
pipeline tests). The cross-contract checks fail when one contract's enum or pattern moves
without the others.
"""

from typing import Any

import pytest
from jsonschema import Draft202012Validator

from drift.contract_tools import (
    classifier_errors,
    classifier_schema,
    events_schema,
    golden_cases,
    openapi,
)

TEAMS = {"product", "engineering", "marketing", "finance"}


def test_schema_is_valid_json_schema() -> None:
    Draft202012Validator.check_schema(classifier_schema())


@pytest.mark.parametrize(
    "case",
    [c for c in golden_cases()["message_cases"] if "example_output" in c],  # G28 never reaches it
    ids=lambda c: c["id"],
)
def test_golden_example_output_validates(case: dict[str, Any]) -> None:
    assert classifier_errors(case["example_output"]) == []
    assert case["example_output"]["label"] == case["expected_label"]


VALID = {
    "label": "revision",
    "target_decision_id": "D-004",
    "confidence": 0.78,
    "statement": "Public launch moved to March 24.",
    "title": None,
    "team": None,
}


@pytest.mark.parametrize(
    "change",
    [
        {"label": "maybe"},
        {"target_decision_id": None},  # revision needs a target
        {"target_decision_id": "decision-4"},
        {"confidence": 1.2},
        {"statement": None},
        {"statement": "x" * 241},
        {"title": "Launch"},  # title is for new_decision only
        {"team": "legal"},
        {"rationale": "extra keys are off-schema"},
        {"label": "not_decision"},  # not_decision must null everything else
        {"label": "new_decision", "target_decision_id": None, "title": None},
    ],
)
def test_divergent_output_fails(change: dict[str, Any]) -> None:
    assert classifier_errors({**VALID, **change})


@pytest.mark.parametrize("field", sorted(VALID))
def test_missing_field_fails(field: str) -> None:
    output = dict(VALID)
    del output[field]
    assert classifier_errors(output)


# ---------------------------------------------------------------------------
# Cross-contract agreement (no database needed; SQL is checked in test_sql_drift)
# ---------------------------------------------------------------------------


def _oa(name: str) -> dict[str, Any]:
    return openapi()["components"]["schemas"][name]


def _ev(name: str) -> dict[str, Any]:
    return events_schema()["$defs"][name]


def _enum(schema: dict[str, Any]) -> set[Any]:
    return {v for v in schema["enum"] if v is not None}


def test_team_enum_agrees() -> None:
    props = classifier_schema()["properties"]
    assert set(_oa("Team")["enum"]) == TEAMS
    assert _enum(_oa("Person")["properties"]["team"]) == TEAMS
    assert _enum(_oa("Ghost")["properties"]["proposed_team"]) == TEAMS
    assert _enum(_ev("DecisionPayload")["properties"]["team"]) == TEAMS
    assert _enum(_ev("GhostPayload")["properties"]["proposed_team"]) == TEAMS
    assert _enum(props["team"]) == TEAMS


def test_ghost_kind_is_the_classifier_labels_minus_not_decision() -> None:
    labels = set(classifier_schema()["properties"]["label"]["enum"]) - {"not_decision"}
    assert _enum(_oa("Ghost")["properties"]["kind"]) == labels
    assert _enum(_ev("GhostPayload")["properties"]["kind"]) == labels


def test_origin_and_usage_state_agree() -> None:
    assert set(_oa("Origin")["enum"]) == set(events_schema()["properties"]["origin"]["enum"])
    assert _enum(_oa("Usage")["properties"]["state"]) == _enum(
        _ev("UsagePayload")["properties"]["state"]
    )


def test_degraded_states_match_the_health_panel() -> None:
    health = _oa("Health")["properties"]
    degraded = _ev("DegradedPayload")["properties"]
    for component in ("memory_layer", "model_provider"):
        assert _enum(health[component]) == _enum(degraded["state"])
        assert component in degraded["component"]["enum"]


def test_decision_id_pattern_agrees() -> None:
    pattern = _oa("Decision")["properties"]["decision_id"]["pattern"]
    assert classifier_schema()["properties"]["target_decision_id"]["pattern"] == pattern
    params = openapi()["paths"]["/decisions/{decision_id}"]["get"]["parameters"]
    assert params[0]["schema"]["pattern"] == pattern


def test_message_ids_are_uuids_everywhere() -> None:
    assert _oa("MessageAccepted")["properties"]["message_id"]["format"] == "uuid"
    assert _oa("Ghost")["properties"]["message_id"]["format"] == "uuid"
    assert events_schema()["properties"]["transaction_id"]["format"] == "uuid"
