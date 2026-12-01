"""Build the web dev fixture: a GET /graph snapshot (openapi.yaml GraphSnapshot) of the seed.

The web app renders it instead of calling the API when ``NEXT_PUBLIC_DV_FIXTURE=1``. Text and
timestamps come from the seed loader's own rules (``dv_api.seed``), with the load date pinned
to ``SEED_CLOCK`` (default 2026-12-02, the date tests and goldens use).

A second fixture, ``web/fixtures/graph.ghosts.json``, is the same snapshot with pending ghosts in
every shape the graph draws (DV-061): a revision of D-004, two competing revisions of D-021, a
new-decision ghost and a cancellation of D-020. The web app picks it with ``?fixture=ghosts``.

Run from the repo root: ``python tools/graph_fixture.py`` (writes both files).
tests/drift/test_web_fixture_drift.py fails when a committed file is stale.
"""

import json
import os
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "api"))

from dv_api.seed import load_moment, render_tokens  # noqa: E402

SEED_PATH = REPO / "seed" / "seed.json"
FIXTURE_PATH = REPO / "web" / "fixtures" / "graph.seed.json"
GHOSTS_FIXTURE_PATH = REPO / "web" / "fixtures" / "graph.ghosts.json"
DEFAULT_CLOCK = "2026-12-02"
# review.ghost_ttl_seconds in contracts/config.yaml; the fixture ghosts were proposed just now.
GHOST_TTL = timedelta(seconds=600)
_MESSAGE_NS = uuid.UUID("6f1d8a52-3c1e-4c8e-9a51-0d5f0e6c0061")

# Pending ghosts for the ghosts fixture. Texts use seed date tokens; versions refer to the seed.
FIXTURE_GHOSTS: list[dict[str, Any]] = [
    {
        "ghost_id": "gh_fxD004revise",
        "kind": "revision",
        "target_decision_id": "D-004",
        "proposed_text": "Public launch moved to {{date_long:+114}}.",
        "confidence": 0.86,
        "candidate_source": "recall",
        "candidate_matches": ["D-004", "D-008", "D-017"],
    },
    {
        "ghost_id": "gh_fxD021cap7k0",
        "kind": "revision",
        "target_decision_id": "D-021",
        "proposed_text": "Monthly cloud spend is capped at $7,000.",
        "confidence": 0.81,
        "candidate_source": "recall",
        "candidate_matches": ["D-021", "D-001"],
    },
    {
        "ghost_id": "gh_fxD021cap6k5",
        "kind": "revision",
        "target_decision_id": "D-021",
        "proposed_text": "Monthly cloud spend is capped at $6,500.",
        "confidence": 0.64,
        "candidate_source": "recall",
        "candidate_matches": ["D-021", "D-001"],
    },
    {
        "ghost_id": "gh_fxnewpresskt",
        "kind": "new_decision",
        "target_decision_id": None,
        "proposed_title": "Launch press kit",
        "proposed_team": "marketing",
        "proposed_text": "A press kit ships to twelve outlets a week before launch.",
        "confidence": 0.72,
        "candidate_source": "all_active",
        "candidate_matches": ["D-008", "D-017"],
    },
    {
        "ghost_id": "gh_fxD020cancel",
        "kind": "cancellation",
        "target_decision_id": "D-020",
        "proposed_text": "The annual discount is dropped from the pricing page.",
        "confidence": 0.77,
        "candidate_source": "recall",
        "candidate_matches": ["D-020", "D-007"],
    },
]


def _stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def build_snapshot(seed: dict[str, Any], now: datetime) -> dict[str, Any]:
    """The snapshot the seed sandbox serves from GET /graph right after loading (no ghosts)."""
    load_date = now.date()
    decisions: list[dict[str, Any]] = []
    versions: list[dict[str, Any]] = []
    for d in seed["decisions"]:
        ordered = sorted(d["versions"], key=lambda v: v["version"])
        decisions.append(
            {
                "decision_id": d["decision_id"],
                "title": render_tokens(d["title"], load_date),
                "team": d["team"],
                "status": d["status"],
                "current_version": ordered[-1]["version"],
                "owner_id": d.get("owner"),
            }
        )
        for v in ordered:
            quote = v.get("source_quote")
            versions.append(
                {
                    "decision_id": d["decision_id"],
                    "version": v["version"],
                    "kind": v["kind"],
                    "text": render_tokens(v["text"], load_date),
                    "confidence": None,
                    "author_id": v.get("author"),
                    "source_message_id": None,
                    "source_quote": render_tokens(quote, load_date) if quote else None,
                    "created_at": _stamp(now - timedelta(days=v["days_ago"])),
                }
            )
    edges = [{"from": e["from"], "to": e["to"], "kind": e["kind"]} for e in seed["edges"]]
    return {
        "decisions": decisions,
        "versions": versions,
        "edges": edges,
        "ghosts": [],
        "last_event_id": "0-0",
    }


def add_ghosts(snapshot: dict[str, Any], now: datetime) -> dict[str, Any]:
    """The snapshot with FIXTURE_GHOSTS pending, competition computed per ghost-state-machine §2."""
    load_date = now.date()
    current = {d["decision_id"]: d["current_version"] for d in snapshot["decisions"]}
    ghosts: list[dict[str, Any]] = []
    for spec in FIXTURE_GHOSTS:
        target = spec["target_decision_id"]
        ghosts.append(
            {
                "ghost_id": spec["ghost_id"],
                "kind": spec["kind"],
                "target_decision_id": target,
                "base_version": current[target] if target else None,
                "message_id": str(uuid.uuid5(_MESSAGE_NS, spec["ghost_id"])),
                "proposed_text": render_tokens(spec["proposed_text"], load_date),
                "proposed_title": spec.get("proposed_title"),
                "proposed_team": spec.get("proposed_team"),
                "confidence": spec["confidence"],
                "adversary_challenge": None,
                "candidate_source": spec["candidate_source"],
                "candidate_matches": [
                    {"decision_id": m, "rank": i + 1, "current_version": current[m]}
                    for i, m in enumerate(spec["candidate_matches"])
                ],
                "competing_with": [],
                "status": "pending",
                "expires_at": _stamp(now + GHOST_TTL),
            }
        )
    # Competition is computed: pending revision/cancellation ghosts sharing a target.
    for g in ghosts:
        if g["kind"] == "new_decision":
            continue
        g["competing_with"] = [
            o["ghost_id"]
            for o in ghosts
            if o is not g
            and o["kind"] != "new_decision"
            and o["target_decision_id"] == g["target_decision_id"]
        ]
    return {**snapshot, "ghosts": ghosts, "last_event_id": f"{len(ghosts)}-0"}


def _dump(snapshot: dict[str, Any]) -> str:
    return json.dumps(snapshot, indent=2, ensure_ascii=False) + "\n"


def render(seed_path: Path = SEED_PATH, clock: str = DEFAULT_CLOCK) -> str:
    seed = json.loads(seed_path.read_text(encoding="utf-8"))
    return _dump(build_snapshot(seed, load_moment({"SEED_CLOCK": clock})))


def render_ghosts(seed_path: Path = SEED_PATH, clock: str = DEFAULT_CLOCK) -> str:
    """The ghosts fixture: the seed snapshot plus every pending ghost shape."""
    seed = json.loads(seed_path.read_text(encoding="utf-8"))
    now = load_moment({"SEED_CLOCK": clock})
    return _dump(add_ghosts(build_snapshot(seed, now), now))


def main() -> None:
    clock = os.environ.get("SEED_CLOCK", DEFAULT_CLOCK)
    FIXTURE_PATH.parent.mkdir(parents=True, exist_ok=True)
    for path, build in ((FIXTURE_PATH, render), (GHOSTS_FIXTURE_PATH, render_ghosts)):
        path.write_text(build(clock=clock), encoding="utf-8")
        print(f"wrote {path.relative_to(REPO)} (SEED_CLOCK={clock})")


if __name__ == "__main__":
    main()
