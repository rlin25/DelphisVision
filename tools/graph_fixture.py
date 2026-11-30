"""Build the web dev fixture: a GET /graph snapshot (openapi.yaml GraphSnapshot) of the seed.

The web app renders it instead of calling the API when ``NEXT_PUBLIC_DV_FIXTURE=1``. Text and
timestamps come from the seed loader's own rules (``dv_api.seed``), with the load date pinned
to ``SEED_CLOCK`` (default 2026-12-02, the date tests and goldens use).

Run from the repo root: ``python tools/graph_fixture.py`` (writes ``web/fixtures/graph.seed.json``).
tests/drift/test_web_fixture_drift.py fails when the committed file is stale.
"""

import json
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "api"))

from dv_api.seed import load_moment, render_tokens  # noqa: E402

SEED_PATH = REPO / "seed" / "seed.json"
FIXTURE_PATH = REPO / "web" / "fixtures" / "graph.seed.json"
DEFAULT_CLOCK = "2026-12-02"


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


def render(seed_path: Path = SEED_PATH, clock: str = DEFAULT_CLOCK) -> str:
    seed = json.loads(seed_path.read_text(encoding="utf-8"))
    snapshot = build_snapshot(seed, load_moment({"SEED_CLOCK": clock}))
    return json.dumps(snapshot, indent=2, ensure_ascii=False) + "\n"


def main() -> None:
    clock = os.environ.get("SEED_CLOCK", DEFAULT_CLOCK)
    FIXTURE_PATH.parent.mkdir(parents=True, exist_ok=True)
    FIXTURE_PATH.write_text(render(clock=clock), encoding="utf-8")
    print(f"wrote {FIXTURE_PATH.relative_to(REPO)} (SEED_CLOCK={clock})")


if __name__ == "__main__":
    main()
