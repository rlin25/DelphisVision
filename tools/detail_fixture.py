"""Build the web dev fixture for the drawer: GET /decisions/{id} replies (openapi.yaml
DecisionDetail) for every seed decision, keyed by decision_id.

The web app reads it instead of calling the API when ``NEXT_PUBLIC_DV_FIXTURE=1``, so the
evidence and people panels render in screenshots. Versions, evidence and people follow the seed
loader's rules (``dv_api.seed``): one ready evidence row per version holding its source quote,
and one involvement per person (owner beats author beats stakeholder). The load date is pinned
to ``SEED_CLOCK`` (default 2026-12-02), like ``tools/graph_fixture.py``.

Run from the repo root: ``python tools/detail_fixture.py`` (writes
``web/fixtures/decisions.seed.json``). tests/drift/test_web_detail_fixture_drift.py fails when the
committed file is stale.
"""

import json
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "api"))

from dv_api.seed import _involvements, load_moment, render_tokens  # noqa: E402

SEED_PATH = REPO / "seed" / "seed.json"
FIXTURE_PATH = REPO / "web" / "fixtures" / "decisions.seed.json"
DEFAULT_CLOCK = "2026-12-02"
_INVOLVEMENT_ORDER = {"owner": 0, "author": 1, "stakeholder": 2}


def _stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def build_details(seed: dict[str, Any], now: datetime) -> dict[str, dict[str, Any]]:
    """decision_id -> the DecisionDetail the seed sandbox serves right after loading."""
    load_date = now.date()
    people = {p["person_id"]: p for p in seed["people"]}
    details: dict[str, dict[str, Any]] = {}
    for d in seed["decisions"]:
        ordered = sorted(d["versions"], key=lambda v: v["version"])
        versions: list[dict[str, Any]] = []
        evidence: list[dict[str, Any]] = []
        for v in ordered:
            quote = render_tokens(v["source_quote"], load_date) if v.get("source_quote") else None
            versions.append(
                {
                    "decision_id": d["decision_id"],
                    "version": v["version"],
                    "kind": v["kind"],
                    "text": render_tokens(v["text"], load_date),
                    "confidence": None,
                    "author_id": v.get("author"),
                    "source_message_id": None,
                    "source_quote": quote,
                    "created_at": _stamp(now - timedelta(days=v["days_ago"])),
                }
            )
            evidence.append(
                {
                    "version": v["version"],
                    "status": "ready",
                    "reconciled": None,
                    "quotes": [{"text": quote}] if quote else [],
                    "history": [],
                }
            )
        involved = sorted(
            _involvements(d).items(),
            key=lambda kv: (_INVOLVEMENT_ORDER[kv[1]], people[kv[0]]["name"], kv[0]),
        )
        details[d["decision_id"]] = {
            "decision": {
                "decision_id": d["decision_id"],
                "title": render_tokens(d["title"], load_date),
                "team": d["team"],
                "status": d["status"],
                "current_version": ordered[-1]["version"],
                "owner_id": d.get("owner"),
            },
            "versions": versions,
            "evidence": list(reversed(evidence)),
            "people": [
                {
                    "person_id": pid,
                    "name": people[pid]["name"],
                    "role": people[pid]["role"],
                    "team": people[pid].get("team"),
                    "involvement": role,
                }
                for pid, role in involved
            ],
            "related": [
                {"from": e["from"], "to": e["to"], "kind": e["kind"]}
                for e in seed["edges"]
                if d["decision_id"] in (e["from"], e["to"])
            ],
            "pending_ghosts": [],
        }
    return details


def render(seed_path: Path = SEED_PATH, clock: str = DEFAULT_CLOCK) -> str:
    seed = json.loads(seed_path.read_text(encoding="utf-8"))
    details = build_details(seed, load_moment({"SEED_CLOCK": clock}))
    return json.dumps(details, indent=2, ensure_ascii=False) + "\n"


def main() -> None:
    clock = os.environ.get("SEED_CLOCK", DEFAULT_CLOCK)
    FIXTURE_PATH.parent.mkdir(parents=True, exist_ok=True)
    FIXTURE_PATH.write_text(render(clock=clock), encoding="utf-8")
    print(f"wrote {FIXTURE_PATH.relative_to(REPO)} (SEED_CLOCK={clock})")


if __name__ == "__main__":
    main()
