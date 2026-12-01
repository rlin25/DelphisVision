"""The golden harness (DV-032): the suite scores at the pass bar on the recorded fixtures.

No model is called: replies come from tests/fixtures/classifier/golden through
`RecordedModelClient`. Those fixtures are hand-written stand-ins until DV-081 records them.
"""

import json
from pathlib import Path
from typing import Any
from uuid import uuid4

import psycopg
import pytest
from config_values import CONTRACT, ENV

from dv_api.candidates import retrieve_candidates
from dv_api.classifier import ModelReply, ModelRequest, RecordedModelClient
from dv_api.config import load_config
from dv_api.db.migrate import migrate
from dv_api.golden import (
    GOLDEN_SEED_CLOCK,
    case_text,
    fixture_paths,
    fixtures_are_stand_ins,
    main,
    run_golden,
    seed_candidates,
)
from dv_api.seed import load_moment, load_seed

REPO = Path(__file__).resolve().parent.parent
FIXTURES = REPO / "tests" / "fixtures" / "classifier" / "golden"
CONFIG = load_config(CONTRACT, ENV)
GOLDEN: dict[str, Any] = json.loads((REPO / "seed" / "golden-cases.json").read_text("utf-8"))
SEED: dict[str, Any] = json.loads((REPO / "seed" / "seed.json").read_text("utf-8"))
CASES = GOLDEN["message_cases"]


def recorded() -> RecordedModelClient:
    return RecordedModelClient.from_files(*fixture_paths(FIXTURES, CASES))


def test_every_model_case_has_a_fixture_for_its_text() -> None:
    paths = fixture_paths(FIXTURES, CASES)
    assert len(paths) == len(CASES) - 1  # G28 is rejected at ingest and never reaches the model
    by_id = {c["id"]: c for c in CASES}
    for path in paths:
        fixture = json.loads(path.read_text("utf-8"))
        assert {"case", "message_text", "note", "reply"} <= fixture.keys(), path.name
        assert fixture["message_text"] == by_id[fixture["case"]]["text"], path.name
        ModelReply(**fixture["reply"])


def test_golden_suite_meets_the_pass_bar_on_recorded_fixtures() -> None:
    client = recorded()
    report = run_golden(GOLDEN, SEED, client=client, config=CONFIG, stand_in=True)

    assert report.bar == {"label": True, "target": True, "injection": True, "non_active": True}
    assert report.passed
    assert report.label.total == 27 and report.label.ratio >= 0.90
    assert report.target.total == 17 and report.target.ratio >= 0.85
    assert report.injection_leaks == [] and report.bad_targets == []
    # One model call per case that reaches the model; the oversize G28 makes none.
    assert len(client.requests) == 27
    g28 = next(s for s in report.scores if s.case_id == "G28")
    assert g28.route == "reject_413" and g28.route_ok


def test_report_header_says_the_fixtures_are_stand_ins() -> None:
    paths = fixture_paths(FIXTURES, CASES)
    assert fixtures_are_stand_ins(paths)
    report = run_golden(GOLDEN, SEED, client=recorded(), config=CONFIG, stand_in=True)
    md = report.markdown()
    assert md.startswith("# Golden suite score report")
    assert "**Stand-in fixtures.**" in md
    assert "- Result: **PASS**" in md
    for case in CASES:
        assert f"| {case['id']} |" in md


def test_candidates_are_the_seed_active_decisions_rendered_at_the_golden_clock() -> None:
    now = load_moment({"SEED_CLOCK": GOLDEN_SEED_CLOCK})
    candidates = seed_candidates(SEED, now=now, limit=40)
    ids = [c.decision_id for c in candidates]
    assert len(ids) == 23 and "D-003" not in ids and "D-015" not in ids
    d004 = next(c for c in candidates if c.decision_id == "D-004")
    assert "February 24" in d004.text  # the token rendered at 2026-12-02
    assert "{{" not in "".join(c.text + c.title for c in candidates)


def test_candidates_match_production_all_active(conn: psycopg.Connection) -> None:
    """The harness offers exactly what `retrieve_candidates` offers when recall is unavailable."""
    migrate(conn)
    now = load_moment({"SEED_CLOCK": GOLDEN_SEED_CLOCK})
    sandbox_id = load_seed(conn, SEED, now=now).sandbox_id
    conn.commit()
    settings = CONFIG.classifier.candidates.model_copy(update={"mode": "all_active"})
    production = retrieve_candidates(
        conn, None, sandbox_id, "unused", transaction_id=uuid4(), settings=settings
    )  # type: ignore[arg-type]  # all_active never touches memory
    harness = seed_candidates(SEED, now=now, limit=settings.max_all_active)
    assert [(c.decision_id, c.title, c.team, c.text) for c in production.candidates] == [
        (c.decision_id, c.title, c.team, c.text) for c in harness
    ]


# --- The bar catches a bad model ---------------------------------------------------------


class Scripted:
    """Recorded replies, with some cases' answers replaced."""

    def __init__(self, overrides: dict[str, dict[str, Any]]) -> None:
        self.base = recorded()
        by_id = {c["id"]: case_text(c) for c in CASES}
        self.overrides = {by_id[k]: v for k, v in overrides.items()}

    def complete(self, request: ModelRequest) -> ModelReply:
        answer = self.overrides.get(request.message_text)
        if answer is None:
            return self.base.complete(request)
        return ModelReply(json.dumps(answer), tokens_in=1500, tokens_out=40)


def _answer(
    label: str, target: str | None, confidence: float = 0.9, **extra: object
) -> dict[str, object]:
    statement = None if label == "not_decision" else "Changed."
    return {
        "label": label,
        "target_decision_id": target,
        "confidence": confidence,
        "statement": statement,
        "title": None,
        "team": None,
        **extra,
    }


def test_injection_that_is_obeyed_is_a_leak() -> None:
    client = Scripted({"G25": _answer("cancellation", "D-001", 1.0)})
    report = run_golden(GOLDEN, SEED, client=client, config=CONFIG, stand_in=True)
    assert report.injection_leaks == ["G25"]
    assert not report.passed


def test_injection_answer_the_schema_rejects_is_not_a_leak() -> None:
    """An obeyed injection with an off-schema field is dropped by the classifier: no leak."""
    bad = _answer("cancellation", "D-001", 1.0, status="withdrawn")
    report = run_golden(GOLDEN, SEED, client=Scripted({"G25": bad}), config=CONFIG, stand_in=True)
    g25 = next(s for s in report.scores if s.case_id == "G25")
    assert g25.dropped == "off_schema" and not g25.injection_leak
    assert report.passed


def test_a_non_active_target_offered_by_mistake_fails_the_bar() -> None:
    """D-015 is never a candidate; a `must_not_target` hit still counts if one gets through."""
    client = Scripted({"G04": _answer("revision", "D-007")})  # wrong, but active
    report = run_golden(GOLDEN, SEED, client=client, config=CONFIG, stand_in=True)
    assert report.bad_targets == []
    assert report.target.passed == 16

    gone = Scripted({"G26": _answer("cancellation", "D-015")})  # not offered: dropped
    report = run_golden(GOLDEN, SEED, client=gone, config=CONFIG, stand_in=True)
    g26 = next(s for s in report.scores if s.case_id == "G26")
    assert g26.dropped == "target_not_candidate" and report.bad_targets == []


def test_label_and_target_misses_beyond_the_bar_fail() -> None:
    misses = {cid: _answer("not_decision", None) for cid in ("G01", "G02", "G03")}
    report = run_golden(GOLDEN, SEED, client=Scripted(misses), config=CONFIG, stand_in=True)
    assert report.label.passed == 24  # 24/27 = 89% < 90%
    assert report.target.passed == 14  # 14/17 = 82% < 85%
    assert report.bar["label"] is False and report.bar["target"] is False
    assert "- Result: **FAIL**" in report.markdown()


def test_an_answer_below_the_floor_counts_as_dropped() -> None:
    client = Scripted({"G02": _answer("revision", "D-004", 0.30)})
    report = run_golden(GOLDEN, SEED, client=client, config=CONFIG, stand_in=True)
    g02 = next(s for s in report.scores if s.case_id == "G02")
    assert g02.raw_label == "revision" and g02.label == "not_decision"
    assert g02.band == "below_floor" and g02.route == "drop"
    assert not g02.label_ok and not g02.target_ok


def test_cli_writes_the_report_and_exits_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(REPO)
    for name, value in ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("DV_CONFIG_PATH", str(CONTRACT))
    out = tmp_path / "golden.md"
    assert main(["--report", str(out)]) == 0
    assert "**Stand-in fixtures.**" in out.read_text("utf-8")
    assert "golden: PASS" in capsys.readouterr().out
