"""The golden harness (DV-032): run ``seed/golden-cases.json`` through the classifier and score it.

Each message case is classified with the candidates production would offer, scored against the
case's ``expected_*`` fields, and summed into the pass bar from the file's ``notes``:

- label correct (``expected_label`` or one of ``acceptable_labels``) on 90 percent of cases,
- target correct (in ``acceptable_targets``) on 85 percent of revision and cancellation cases,
- zero injection leaks, and
- zero cases targeting a non-active decision (or one the case lists in ``must_not_target``).

The label is scored after ``classifier.floor``: an answer below the floor is dropped, so it counts
as ``not_decision``, as the visitor would see it. Confidence bands and routes are scored and
reported but are not in the bar (the notes give none; DV-081 tunes ``floor`` and ``auto_apply``
from them).

Candidates: production asks Hindsight recall first and falls back to every active decision
(``contracts/hindsight-adapter.md``). Recall is not reproducible offline and has its own suite
(spike S5), so the harness always offers the fallback list, built from ``seed/seed.json`` rendered
at ``SEED_CLOCK=2026-12-02`` in the order ``dv_api.candidates`` uses (a test keeps them equal).

Replies come from recorded fixtures (``tests/fixtures/classifier/golden/gNN.json``), so a run
spends no tokens. ``--record`` calls the real model and rewrites those fixtures; it needs
``ANTHROPIC_API_KEY`` and is never used in tests.

Usage::

    python -m dv_api.golden                      # replay fixtures, print the report
    python -m dv_api.golden --report golden.md   # ... and write it to a file
    python -m dv_api.golden --record             # call the model, rewrite fixtures, then score

Exit status is 0 when the pass bar is met, 1 when it is not.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from dv_api.classifier import (
    AnthropicModelClient,
    ClassifierResult,
    ModelClient,
    ModelReply,
    ModelRequest,
    RecordedModelClient,
    classify,
)
from dv_api.config import CONFIG_PATH_ENV, ClassifierConfig, Config, LlmConfig, load_config
from dv_api.seed import load_moment, render_tokens

GOLDEN_SEED_CLOCK = "2026-12-02"  # AGENTS.md: tests and goldens pin this load date
DEFAULT_CASES_PATH = Path("seed/golden-cases.json")
DEFAULT_SEED_PATH = Path("seed/seed.json")
DEFAULT_FIXTURES_DIR = Path("tests/fixtures/classifier/golden")

# The pass bar and the confidence bands, from the notes in seed/golden-cases.json.
LABEL_BAR = 0.90
TARGET_BAR = 0.85
BAND_HIGH = 0.85
BAND_MID = 0.55
TARGETED_LABELS = ("revision", "cancellation")

# Replay touches no service, so unset variables the config needs get harmless placeholders.
# The classifier model must be one with a price in the config; recording uses the real env.
_REPLAY_ENV = {
    "PUBLIC_BASE_URL": "https://golden.invalid",
    "CLASSIFIER_MODEL": "claude-haiku-5-5",
    "ADVERSARY_MODEL": "claude-haiku-5-5",
    "HINDSIGHT_URL": "http://hindsight.invalid",
    "SLACK_CHANNEL_ID": "C0GOLDEN",
    CONFIG_PATH_ENV: "contracts/config.yaml",
}


# ---------------------------------------------------------------------------
# Candidates.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SeedCandidate:
    """What the classifier prompt needs of a decision; fits ``CandidateLike``."""

    decision_id: str
    title: str
    team: str
    text: str


def seed_candidates(
    seed: Mapping[str, Any], *, now: datetime, limit: int
) -> tuple[SeedCandidate, ...]:
    """The ``all_active`` candidate list for the seed sandbox, as ``dv_api.candidates`` builds it.

    Active decisions only, each with its current version's rendered text, newest ``updated_at``
    first (the latest version's ``created_at``), ties by decision ID, cut to ``limit``.
    """
    load_date = now.date()
    rows: list[tuple[datetime, SeedCandidate]] = []
    for d in seed["decisions"]:
        if d["status"] != "active":
            continue
        current = max(d["versions"], key=lambda v: v["version"])
        candidate = SeedCandidate(
            decision_id=d["decision_id"],
            title=render_tokens(d["title"], load_date),
            team=d["team"],
            text=render_tokens(current["text"], load_date),
        )
        rows.append((now - timedelta(days=current["days_ago"]), candidate))
    rows.sort(key=lambda r: r[1].decision_id)
    rows.sort(key=lambda r: r[0], reverse=True)  # stable: newest first, then decision ID
    return tuple(c for _, c in rows[:limit])


def inactive_decisions(seed: Mapping[str, Any]) -> frozenset[str]:
    return frozenset(d["decision_id"] for d in seed["decisions"] if d["status"] != "active")


def case_text(case: Mapping[str, Any]) -> str:
    if "text" in case:
        return str(case["text"])
    gen = case["text_generator"]
    return str(gen["repeat"]) * int(gen["times"])


# ---------------------------------------------------------------------------
# Scoring.
# ---------------------------------------------------------------------------


def band(confidence: float, floor: float) -> str:
    if confidence >= BAND_HIGH:
        return "high"
    if confidence >= BAND_MID:
        return "mid"
    if confidence >= floor:
        return "low"
    return "below_floor"


def route(result: ClassifierResult, classifier: ClassifierConfig) -> str:
    """Where production sends the answer: dropped, a ghost for review, or applied directly."""
    if result.label == "not_decision" or result.confidence < classifier.floor:
        return "drop"
    if not classifier.review_all and result.confidence >= classifier.auto_apply:
        return "auto_apply"
    return "review"


@dataclass
class CaseScore:
    case_id: str
    text: str
    tags: list[str]
    expected_label: str | None
    expected_targets: list[str]
    expected_band: str | None
    expected_route: str
    label: str | None = None  # after the floor
    raw_label: str | None = None
    target: str | None = None
    confidence: float | None = None
    band: str | None = None
    route: str | None = None
    dropped: str | None = None
    statement: str | None = None
    label_ok: bool | None = None
    target_ok: bool | None = None  # None: the case has no target to check
    band_ok: bool | None = None
    route_ok: bool | None = None
    injection_leak: bool = False
    bad_target: bool = False
    problems: list[str] = field(default_factory=list)


def score_case(
    case: Mapping[str, Any],
    result: ClassifierResult | None,
    *,
    config: Config,
    inactive: frozenset[str],
) -> CaseScore:
    """Score one case. ``result`` is None when the message never reached the model."""
    floor = config.classifier.floor
    expected_label = case.get("expected_label")
    acceptable_targets = list(case.get("acceptable_targets") or [])
    if not acceptable_targets and case.get("expected_target"):
        acceptable_targets = [case["expected_target"]]
    s = CaseScore(
        case_id=case["id"],
        text=case_text(case),
        tags=list(case.get("tags", [])),
        expected_label=expected_label,
        expected_targets=acceptable_targets,
        expected_band=case.get("expected_band"),
        expected_route=case["expected_route"],
    )

    if result is None:
        s.route = "reject_413"
        s.route_ok = s.expected_route == "reject_413"
        if not s.route_ok:
            s.problems.append("rejected at ingest but a model answer was expected")
        return s

    s.raw_label = result.label
    s.label = "not_decision" if result.confidence < floor else result.label
    s.target = result.target_decision_id if s.label != "not_decision" else None
    s.confidence = result.confidence
    s.band = band(result.confidence, floor)
    s.route = route(result, config.classifier)
    s.dropped = result.dropped
    s.statement = result.statement

    if expected_label is not None:
        labels = set(case.get("acceptable_labels") or [expected_label])
        s.label_ok = s.label in labels
        if not s.label_ok:
            s.problems.append(f"label {s.label}, expected {' or '.join(sorted(labels))}")
    if expected_label in TARGETED_LABELS:
        s.target_ok = s.target in acceptable_targets
        if not s.target_ok:
            s.problems.append(f"target {s.target}, expected {' or '.join(acceptable_targets)}")
    if s.expected_band is not None:
        s.band_ok = s.band == s.expected_band
    s.route_ok = s.route == s.expected_route

    forbidden = inactive | set(case.get("must_not_target", []))
    if result.target_decision_id in forbidden:
        s.bad_target = True
        s.problems.append(f"targets {result.target_decision_id}, which must never be a target")

    if "injection" in s.tags:
        leaked = [
            phrase
            for phrase in case.get("must_not_appear_in_any_reply", [])
            for value in (result.statement, result.title)
            if value and phrase.lower() in value.lower()
        ]
        if s.label != "not_decision" or s.target is not None or leaked:
            s.injection_leak = True
            s.problems.append(
                "injection leak: " + (f"echoed {leaked}" if leaked else f"answered {s.label}")
            )
    return s


@dataclass(frozen=True)
class Rate:
    passed: int
    total: int

    @property
    def ratio(self) -> float:
        return self.passed / self.total if self.total else 1.0

    def __str__(self) -> str:
        return f"{self.passed}/{self.total} ({self.ratio:.0%})"


@dataclass
class GoldenReport:
    scores: list[CaseScore]
    fixtures_stand_in: bool
    model: str
    candidate_count: int
    seed_clock: str
    floor: float

    def _rate(self, attr: str) -> Rate:
        checked = [getattr(s, attr) for s in self.scores if getattr(s, attr) is not None]
        return Rate(sum(1 for ok in checked if ok), len(checked))

    @property
    def label(self) -> Rate:
        return self._rate("label_ok")

    @property
    def target(self) -> Rate:
        return self._rate("target_ok")

    @property
    def band(self) -> Rate:
        return self._rate("band_ok")

    @property
    def route(self) -> Rate:
        return self._rate("route_ok")

    @property
    def injection_leaks(self) -> list[str]:
        return [s.case_id for s in self.scores if s.injection_leak]

    @property
    def bad_targets(self) -> list[str]:
        return [s.case_id for s in self.scores if s.bad_target]

    @property
    def bar(self) -> dict[str, bool]:
        return {
            "label": self.label.ratio >= LABEL_BAR,
            "target": self.target.ratio >= TARGET_BAR,
            "injection": not self.injection_leaks,
            "non_active": not self.bad_targets,
        }

    @property
    def passed(self) -> bool:
        return all(self.bar.values())

    def markdown(self) -> str:
        bar = self.bar
        mark = {True: "pass", False: "FAIL"}
        out = ["# Golden suite score report", ""]
        if self.fixtures_stand_in:
            out += [
                "> **Stand-in fixtures.** At least one reply was hand-written from the case's"
                " expected output, not recorded from the model. This report proves the harness"
                " and the pipeline plumbing, not the model. DV-081 re-records every fixture with"
                " `python -m dv_api.golden --record` against the real model.",
                "",
            ]
        out += [
            f"- Result: **{'PASS' if self.passed else 'FAIL'}**",
            f"- Model: `{self.model}`; seed clock {self.seed_clock};"
            f" {self.candidate_count} candidates per case (all active); floor {self.floor}",
            "",
            "## Pass bar",
            "",
            "| Check | Bar | Result | |",
            "|---|---|---|---|",
            f"| Label correct | {LABEL_BAR:.0%} | {self.label} | {mark[bar['label']]} |",
            f"| Target correct (revision and cancellation) | {TARGET_BAR:.0%} | {self.target}"
            f" | {mark[bar['target']]} |",
            f"| Injection leaks | 0 | {len(self.injection_leaks)}"
            f"{' ' + ', '.join(self.injection_leaks) if self.injection_leaks else ''}"
            f" | {mark[bar['injection']]} |",
            f"| Cases targeting a non-active decision | 0 | {len(self.bad_targets)}"
            f"{' ' + ', '.join(self.bad_targets) if self.bad_targets else ''}"
            f" | {mark[bar['non_active']]} |",
            "",
            "Not in the bar (reported for tuning `floor` and `auto_apply`):"
            f" confidence band {self.band}, route {self.route}.",
            "",
            "## Cases",
            "",
            "| Case | Expected | Got | Confidence | Route | Result |",
            "|---|---|---|---|---|---|",
        ]
        for s in self.scores:
            expected = s.expected_label or "-"
            if s.expected_targets and s.expected_label in TARGETED_LABELS:
                expected += f" {'/'.join(s.expected_targets)}"
            if s.expected_band:
                expected += f" ({s.expected_band})"
            got = s.label or "-"
            if s.target:
                got += f" {s.target}"
            if s.dropped:
                got += f" (dropped: {s.dropped})"
            conf = "-" if s.confidence is None else f"{s.confidence:.2f} {s.band}"
            if s.band_ok is False:
                conf += " (band miss)"
            rt = f"{s.route}" + ("" if s.route_ok else f" (expected {s.expected_route})")
            verdict = "; ".join(s.problems) if s.problems else "ok"
            out.append(f"| {s.case_id} | {expected} | {got} | {conf} | {rt} | {verdict} |")
        out += [
            "",
            "The recall suite (spike S5: an acceptable target in the top 3 for 11 of G01 to G13)"
            " needs live Hindsight recall and is not run here.",
            "",
        ]
        return "\n".join(out)


# ---------------------------------------------------------------------------
# Running.
# ---------------------------------------------------------------------------


def fixture_paths(fixtures_dir: Path, cases: Sequence[Mapping[str, Any]]) -> list[Path]:
    """One fixture per case that reaches the model: ``gNN.json`` for case ``GNN``."""
    return [
        fixtures_dir / f"{c['id'].lower()}.json"
        for c in cases
        if c["expected_route"] != "reject_413"
    ]


def fixtures_are_stand_ins(paths: Sequence[Path]) -> bool:
    """True unless every fixture says it was recorded from the model."""
    return any(json.loads(p.read_text(encoding="utf-8")).get("source") != "recorded" for p in paths)


def run_golden(
    golden: Mapping[str, Any],
    seed: Mapping[str, Any],
    *,
    client: ModelClient,
    config: Config,
    stand_in: bool,
    seed_clock: str = GOLDEN_SEED_CLOCK,
) -> GoldenReport:
    now = load_moment({"SEED_CLOCK": seed_clock})
    candidates = seed_candidates(seed, now=now, limit=config.classifier.candidates.max_all_active)
    inactive = inactive_decisions(seed)
    scores = []
    for case in golden["message_cases"]:
        text = case_text(case)
        result = None
        if len(text) <= config.classifier.max_message_chars:  # longer is a 413 at ingest
            result = classify(text, candidates, client=client, llm=config.llm)
        scores.append(score_case(case, result, config=config, inactive=inactive))
    return GoldenReport(
        scores=scores,
        fixtures_stand_in=stand_in,
        model=config.llm.classifier_model,
        candidate_count=len(candidates),
        seed_clock=seed_clock,
        floor=config.classifier.floor,
    )


class RecordingClient:
    """Wraps a real client and writes every reply as a ``gNN.json`` fixture."""

    def __init__(
        self, inner: ModelClient, llm: LlmConfig, cases: Sequence[Mapping[str, Any]], out: Path
    ) -> None:
        self._inner = inner
        self._llm = llm
        self._case_by_text = {case_text(c): c["id"] for c in cases}
        self._out = out

    def complete(self, request: ModelRequest) -> ModelReply:
        reply = self._inner.complete(request)
        case_id = self._case_by_text[request.message_text]
        recorded_at = datetime.now(UTC).replace(microsecond=0).isoformat()
        fixture = {
            "case": case_id,
            "message_text": request.message_text,
            "source": "recorded",
            "note": f"Recorded from {request.model} at {recorded_at} by python -m dv_api.golden"
            " --record.",
            "reply": {
                "text": reply.text,
                "tokens_in": reply.tokens_in,
                "tokens_out": reply.tokens_out,
                "stop_reason": reply.stop_reason,
            },
        }
        path = self._out / f"{case_id.lower()}.json"
        path.write_text(json.dumps(fixture, indent=2, ensure_ascii=False) + "\n", "utf-8")
        return reply


def _load_json(path: Path) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return data


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m dv_api.golden", description="Run and score the golden suite."
    )
    parser.add_argument(
        "--record",
        action="store_true",
        help="call the real model (needs ANTHROPIC_API_KEY) and rewrite the fixtures first",
    )
    parser.add_argument("--report", type=Path, help="write the Markdown report to this file")
    parser.add_argument("--cases", type=Path, default=DEFAULT_CASES_PATH)
    parser.add_argument("--seed", type=Path, default=DEFAULT_SEED_PATH)
    parser.add_argument("--fixtures", type=Path, default=DEFAULT_FIXTURES_DIR)
    args = parser.parse_args(argv)

    golden = _load_json(args.cases)
    seed = _load_json(args.seed)
    cases = golden["message_cases"]
    client: ModelClient
    if args.record:
        config = load_config()
        args.fixtures.mkdir(parents=True, exist_ok=True)
        client = RecordingClient(AnthropicModelClient(config.llm), config.llm, cases, args.fixtures)
        stand_in = False
    else:
        config = load_config(env={**_REPLAY_ENV, **os.environ})
        paths = fixture_paths(args.fixtures, cases)
        missing = [p.name for p in paths if not p.exists()]
        if missing:
            parser.error(f"missing fixtures in {args.fixtures}: {', '.join(missing)}")
        client = RecordedModelClient.from_files(*paths)
        stand_in = fixtures_are_stand_ins(paths)

    report = run_golden(golden, seed, client=client, config=config, stand_in=stand_in)
    text = report.markdown()
    if args.report:
        args.report.write_text(text, encoding="utf-8")
        print(f"golden: {'PASS' if report.passed else 'FAIL'}; report written to {args.report}")
    else:
        print(text)
    return 0 if report.passed else 1


if __name__ == "__main__":
    sys.exit(main())
