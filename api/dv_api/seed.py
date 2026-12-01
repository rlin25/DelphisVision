"""Seed loader: builds the seed sandbox in Postgres from ``seed/seed.json``.

Date tokens in decision text (``{{date_long:+N}}`` -> "January 20",
``{{date_short:+N}}`` -> "Jan 20") render N days after the load date, and each
version's ``days_ago`` places its ``created_at`` before the load moment.
``SEED_CLOCK=YYYY-MM-DD`` pins the load date (midnight UTC); otherwise it is now.

Loading is idempotent: the seed sandbox is found by its bank ID and its rows are
replaced in one transaction, so the sandbox ID stays stable across reloads.

Run with ``python -m dv_api.seed [path/to/seed.json]`` (reads DATABASE_URL, migrates first).
"""

import json
import os
import re
import sys
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from uuid import UUID

import psycopg
from psycopg.types.json import Jsonb

from dv_api.db import connect
from dv_api.db.migrate import migrate

SEED_BANK_ID = "dv-seed"  # contracts/config.yaml seed.seed_bank_id
DEFAULT_SEED_PATH = Path("seed/seed.json")

_MONTHS = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)
_TOKEN = re.compile(r"\{\{(date_long|date_short):\+(\d+)\}\}")


@dataclass(frozen=True)
class SeedCounts:
    sandbox_id: UUID
    people: int
    decisions: int
    versions: int
    edges: int


def load_moment(env: dict[str, str] | None = None) -> datetime:
    """The instant the seed is considered loaded: SEED_CLOCK at midnight UTC, else now."""
    clock = (os.environ if env is None else env).get("SEED_CLOCK")
    if clock:
        return datetime.combine(date.fromisoformat(clock), datetime.min.time(), tzinfo=UTC)
    return datetime.now(UTC)


def render_tokens(text: str, load_date: date) -> str:
    """Replace date tokens with dates N days after ``load_date``. Unknown tokens are an error."""

    def sub(m: re.Match[str]) -> str:
        d = load_date + timedelta(days=int(m.group(2)))
        month = _MONTHS[d.month - 1]
        return f"{month if m.group(1) == 'date_long' else month[:3]} {d.day}"

    rendered = _TOKEN.sub(sub, text)
    if "{{" in rendered:
        raise ValueError(f"unrecognized seed token in: {text!r}")
    return rendered


def _involvements(decision: dict[str, Any]) -> dict[str, str]:
    """One involvement per person: owner beats author beats stakeholder."""
    roles: dict[str, str] = {}
    if decision.get("owner"):
        roles[decision["owner"]] = "owner"
    for v in decision["versions"]:
        if v.get("author"):
            roles.setdefault(v["author"], "author")
    for person_id in decision.get("stakeholders", []):
        roles.setdefault(person_id, "stakeholder")
    return roles


def load_seed(
    conn: psycopg.Connection,
    seed: dict[str, Any],
    *,
    now: datetime,
    bank_id: str = SEED_BANK_ID,
    state: Literal["ready", "provisioning"] = "ready",
) -> SeedCounts:
    """Create or replace the seed sandbox from parsed seed JSON, in one transaction.

    ``state="provisioning"`` keeps visitors from copying the seed until its Hindsight bank is
    built (the seed bank builder, ``dv_api.seed_bank``, marks it ready afterwards).
    """
    load_date = now.date()
    decisions = seed["decisions"]
    decision_seq = max(int(d["decision_id"].removeprefix("D-")) for d in decisions)

    with conn.transaction():
        row = conn.execute(
            "INSERT INTO sandboxes (kind, state, bank_id, decision_seq)"
            " VALUES ('seed', %s, %s, %s)"
            " ON CONFLICT (bank_id) DO UPDATE"
            " SET state = EXCLUDED.state, decision_seq = EXCLUDED.decision_seq"
            " RETURNING sandbox_id, kind",
            (state, bank_id, decision_seq),
        ).fetchone()
        assert row is not None
        sandbox_id, kind = row
        if kind != "seed":
            raise RuntimeError(f"bank {bank_id!r} belongs to a {kind} sandbox, not the seed")

        # Decisions cascade to versions, decision_people, edges and evidence.
        conn.execute("DELETE FROM decisions WHERE sandbox_id = %s", (sandbox_id,))
        conn.execute("DELETE FROM people WHERE sandbox_id = %s", (sandbox_id,))

        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO people (sandbox_id, person_id, name, role, team)"
                " VALUES (%s, %s, %s, %s, %s)",
                [
                    (sandbox_id, p["person_id"], p["name"], p["role"], p.get("team"))
                    for p in seed["people"]
                ],
            )

            versions: list[tuple[Any, ...]] = []
            evidence: list[tuple[Any, ...]] = []
            involvement: list[tuple[Any, ...]] = []
            for d in decisions:
                ordered = sorted(d["versions"], key=lambda v: v["version"])
                stamps = [now - timedelta(days=v["days_ago"]) for v in ordered]
                cur.execute(
                    "INSERT INTO decisions (sandbox_id, decision_id, title, team, owner_id,"
                    " status, current_version, created_at, updated_at)"
                    " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (
                        sandbox_id,
                        d["decision_id"],
                        render_tokens(d["title"], load_date),
                        d["team"],
                        d.get("owner"),
                        d["status"],
                        ordered[-1]["version"],
                        stamps[0],
                        stamps[-1],
                    ),
                )
                for v, created_at in zip(ordered, stamps, strict=True):
                    quote = v.get("source_quote")
                    quote = render_tokens(quote, load_date) if quote else None
                    versions.append(
                        (
                            sandbox_id,
                            d["decision_id"],
                            v["version"],
                            v["kind"],
                            render_tokens(v["text"], load_date),
                            v.get("author"),
                            quote,
                            created_at,
                        )
                    )
                    # ghost-state-machine.md §9: seed versions are inserted ready, quotes from
                    # source_quote. Seed quotes have no source message, and openapi.yaml makes
                    # source_message_id optional but not nullable, so the key is left out.
                    quotes = [{"text": quote}] if quote else []
                    evidence.append(
                        (sandbox_id, d["decision_id"], v["version"], Jsonb(quotes), created_at)
                    )
                involvement.extend(
                    (sandbox_id, d["decision_id"], person_id, role)
                    for person_id, role in _involvements(d).items()
                )

            cur.executemany(
                "INSERT INTO decision_versions (sandbox_id, decision_id, version, kind, text,"
                " author_id, source_quote, created_at)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                versions,
            )
            cur.executemany(
                "INSERT INTO decision_evidence (sandbox_id, decision_id, version, status,"
                " quotes, updated_at) VALUES (%s, %s, %s, 'ready', %s, %s)",
                evidence,
            )
            cur.executemany(
                "INSERT INTO decision_people (sandbox_id, decision_id, person_id, involvement)"
                " VALUES (%s, %s, %s, %s)",
                involvement,
            )
            cur.executemany(
                "INSERT INTO decision_edges (sandbox_id, from_decision, to_decision, kind,"
                " created_at) VALUES (%s, %s, %s, %s, %s)",
                [(sandbox_id, e["from"], e["to"], e["kind"], now) for e in seed["edges"]],
            )

    return SeedCounts(
        sandbox_id=sandbox_id,
        people=len(seed["people"]),
        decisions=len(decisions),
        versions=len(versions),
        edges=len(seed["edges"]),
    )


def main() -> None:
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_SEED_PATH
    seed = json.loads(path.read_text(encoding="utf-8"))
    with connect() as conn:
        migrate(conn)
        counts = load_seed(conn, seed, now=load_moment())
    print(
        f"seed sandbox {counts.sandbox_id}: {counts.decisions} decisions,"
        f" {counts.versions} versions, {counts.edges} edges, {counts.people} people"
    )


if __name__ == "__main__":
    main()
