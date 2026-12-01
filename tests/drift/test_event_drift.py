"""SSE envelopes vs contracts/events.schema.json.

PAYLOADS holds the required fields of one valid payload per event type. Adding or removing an
event type in the contract fails test_every_event_type_has_a_sample until this file is updated
in the same contract-change PR. Code that builds envelopes validates them with event_errors().
"""

import copy
from collections.abc import Callable
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from drift.contract_tools import event_errors, events_schema

GHOST = {
    "ghost_id": "gh_abcdefghijkl",
    "kind": "revision",
    "message_id": "4c1f6a2e-0d8b-4a8e-9d55-2f0f2b7c1a10",
    "confidence": 0.78,
    "expires_at": "2026-12-02T10:10:00Z",
}

PAYLOADS: dict[str, dict[str, Any]] = {
    "decision.created": {
        "decision_id": "D-026",
        "title": "Beta pricing",
        "team": "finance",
        "version": 1,
    },
    "decision.revised": {
        "decision_id": "D-004",
        "version": 4,
        "previous_version": 3,
        "text": "Public launch moved to March 24.",
        "ghost_id": "gh_abcdefghijkl",
    },
    "decision.withdrawn": {"decision_id": "D-015", "version": 2, "ghost_id": "gh_abcdefghijkl"},
    "ghost.proposed": GHOST,
    "ghost.competing": GHOST,
    "ghost.rejected": {"ghost_id": "gh_abcdefghijkl", "reason": "rejected"},
    "ghost.expired": {"ghost_id": "gh_abcdefghijkl", "reason": "expired_never_reviewed"},
    "adversary.challenge": {
        "ghost_id": "gh_abcdefghijkl",
        "challenge": "Marketing already booked.",
    },
    "evidence.ready": {"decision_id": "D-004", "quotes": []},
    "evidence.unavailable": {"decision_id": "D-004", "version": 4},
    "message.failed": {"message_id": "4c1f6a2e-0d8b-4a8e-9d55-2f0f2b7c1a10", "reason": "timeout"},
    "usage.updated": {"used": 0.02, "limit": 0.5, "state": "ok"},
    "system.degraded": {"component": "memory_layer", "state": "slow"},
    "system.resync": {"reason": "stream_trimmed"},
}


def envelope(kind: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "event_id": "1764669600000-0",
        "sandbox_id": "0b8f7f1e-5d7c-4f57-a4f1-6f4b8d9b2c11",
        "type": kind,
        "version_counter": 7,
        "origin": "external",
        "transaction_id": "9a3e2c55-1f0b-4d7e-8a4c-3b2d1e0f9a87",
        "ts": "2026-12-02T10:00:00Z",
        "payload": copy.deepcopy(PAYLOADS[kind] if payload is None else payload),
    }


def test_schema_is_valid_json_schema() -> None:
    Draft202012Validator.check_schema(events_schema())


def test_every_event_type_has_a_sample() -> None:
    assert set(events_schema()["properties"]["type"]["enum"]) == set(PAYLOADS)


def test_every_event_type_has_a_payload_schema() -> None:
    covered: set[str] = set()
    for branch in events_schema()["allOf"]:
        condition = branch["if"]["properties"]["type"]
        covered |= {condition["const"]} if "const" in condition else set(condition["enum"])
    assert covered == set(PAYLOADS)


@pytest.mark.parametrize("kind", sorted(PAYLOADS))
def test_valid_sample_passes(kind: str) -> None:
    assert event_errors(envelope(kind)) == []


@pytest.mark.parametrize(
    "field", ["event_id", "sandbox_id", "type", "version_counter", "origin", "transaction_id", "ts"]
)
def test_missing_envelope_field_fails(field: str) -> None:
    event = envelope("decision.created")
    del event[field]
    assert event_errors(event)


@pytest.mark.parametrize(
    ("kind", "field"),
    [(kind, field) for kind, payload in sorted(PAYLOADS.items()) for field in payload],
)
def test_missing_payload_field_fails(kind: str, field: str) -> None:
    payload = copy.deepcopy(PAYLOADS[kind])
    del payload[field]
    assert event_errors(envelope(kind, payload)), f"{kind} accepted a payload without {field}"


@pytest.mark.parametrize(
    "mutate",
    [
        lambda e: e.update(type="decision.exploded"),
        lambda e: e.update(origin="internal"),
        lambda e: e.update(version_counter=0),
        lambda e: e.update(transaction_id="not-a-uuid"),
        lambda e: e.update(ts="yesterday"),
        lambda e: e.update(ts="2026-12-02T10:00:00"),  # no UTC offset
        lambda e: e.update(ts="2026-12-02"),
        lambda e: e.update(ts="2026-13-02T10:00:00Z"),
        lambda e: e["payload"].update(team="legal"),
        lambda e: e["payload"].update(version=0),
    ],
)
def test_divergent_envelope_fails(mutate: Callable[[dict[str, Any]], object]) -> None:
    event = envelope("decision.created")
    mutate(event)
    assert event_errors(event)


def test_payload_is_checked_against_its_own_type() -> None:
    assert event_errors(envelope("decision.revised", PAYLOADS["ghost.rejected"]))
    assert event_errors(envelope("adversary.challenge", {"ghost_id": "g", "challenge": "x" * 281}))


def test_evidence_ready_version_is_optional_but_checked() -> None:
    payload = {"decision_id": "D-004", "version": 4, "quotes": [], "reconciled": True}
    assert event_errors(envelope("evidence.ready", payload)) == []
    assert event_errors(envelope("evidence.ready", {**payload, "version": 0}))
    assert event_errors(envelope("evidence.unavailable", {"decision_id": "D-004", "version": 0}))
