"""Seed bank builder (DV-034): the Hindsight bank every visitor sandbox is cloned from.

Builds ``seed.seed_bank_id`` (``dv-seed``) from ``seed/seed.json``:

1. Loads the seed sandbox's rows with ``dv_api.seed.load_seed`` in state ``provisioning``, so
   ``POST /session`` (DV-021, ``sandboxes._copy_seed_rows``) refuses to copy a seed whose bank is
   not built yet and visitors see "demo is resting" instead of a half-built bank.
2. Deletes and recreates the bank (the adapter contract needs a fresh bank).
3. Retains every seed version oldest first, waiting after each one until consolidation has folded
   it into its decision's observation (``evidence_for`` reports ``ready``), so each decision's
   observation history records its versions in order.
4. Checks that the bank clones cleanly (spike S7): a throwaway clone recalls the seed's decisions
   and is deleted again.
5. Records the build in Redis (``seed_bank_key``) and marks the seed sandbox ``ready``, which is
   what DV-021's provisioning and warm pool wait for.

Rerunning is idempotent: when the seed sandbox is ready and the recorded fingerprint matches the
seed file and bank settings, nothing is touched and no model call is made. ``--force`` rebuilds.

Run with ``python -m dv_api.seed_bank [--force] [--no-verify] [path/to/seed.json]``. Needs
DATABASE_URL, REDIS_URL, DV_CONFIG_PATH and the config's variables (HINDSIGHT_URL among them);
Hindsight itself needs its model provider key. ``SEED_CLOCK`` pins the load date as for the loader.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import sys
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
import redis

from dv_api.config import Config, ConfigError, load_config
from dv_api.db import connect
from dv_api.db.migrate import migrate
from dv_api.memory import (
    BankConfig,
    DecisionVersionText,
    MemoryLayer,
    MemoryLayerError,
    RetainHandle,
    memory_from_config,
)
from dv_api.outbox import redis_client
from dv_api.seed import load_moment, load_seed, render_tokens

log = logging.getLogger(__name__)

# Seed versions have no chat message behind them; the spike tagged them the same way.
SEED_SOURCE = "seed"
# One builder at a time (arbitrary constant, "DV_S").
_BUILD_LOCK = 0x44565F53


def seed_bank_key(bank_id: str) -> str:
    """Redis hash recording the last completed build of ``bank_id``."""
    return f"dv:seed_bank:{bank_id}"


class SeedBankError(Exception):
    """The build could not finish. The seed sandbox stays ``provisioning``; rerun the builder."""


@dataclass(frozen=True)
class BuildResult:
    bank_id: str
    fingerprint: str
    skipped: bool
    versions: int = 0
    seconds: float = 0.0


def fingerprint(seed_raw: bytes, bank: BankConfig) -> str:
    """What a built bank depends on: the seed file's bytes and the bank's settings."""
    digest = hashlib.sha256(seed_raw)
    digest.update(b"\0")
    settings = [bank.observations_mission, bank.retain_extraction_mode, bank.enable_observations]
    digest.update(json.dumps(settings).encode())
    return digest.hexdigest()


def seed_versions(seed: dict[str, Any], now: datetime) -> list[DecisionVersionText]:
    """Every seed version as retained text, oldest first (ties by decision ID, then version).

    Texts and timestamps are rendered exactly as ``load_seed`` renders them for the same ``now``.
    """
    load_date = now.date()
    out = [
        DecisionVersionText(
            decision_id=d["decision_id"],
            version=v["version"],
            text=render_tokens(v["text"], load_date),
            team=d["team"],
            author=v.get("author") or "",
            source_message_id=SEED_SOURCE,
            occurred_at=now - timedelta(days=v["days_ago"]),
        )
        for d in seed["decisions"]
        for v in d["versions"]
    ]
    out.sort(key=lambda v: (v.occurred_at, v.decision_id, v.version))
    return out


def is_built(
    conn: psycopg.Connection, r: redis.Redis, bank_id: str, expected: str
) -> bool:  # fmt: skip
    """The seed sandbox is ready and its bank was built from this seed and these settings."""
    row = conn.execute(
        "SELECT 1 FROM sandboxes WHERE bank_id = %s AND kind = 'seed' AND state = 'ready'",
        (bank_id,),
    ).fetchone()
    if row is None:
        return False
    recorded = r.hget(seed_bank_key(bank_id), "fingerprint")
    return recorded is not None and recorded.decode() == expected


def build_seed_bank(
    conn: psycopg.Connection,
    memory: MemoryLayer,
    r: redis.Redis,
    seed_raw: bytes,
    *,
    now: datetime,
    bank_id: str,
    bank_config: BankConfig,
    poll_interval_seconds: float,
    give_up_seconds: float,
    force: bool = False,
    verify: bool = True,
    verify_bank_id: str | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> BuildResult:
    """Build the seed bank and mark the seed sandbox ready, unless that is already done.

    ``conn`` must be an autocommit connection: each step commits by itself, so the sandbox's
    ``provisioning`` state is visible to ``POST /session`` while the bank is being built.
    ``give_up_seconds`` bounds the wait for each version's consolidation.
    """
    if not conn.autocommit:
        raise RuntimeError("needs an autocommit connection; each step commits by itself")
    expected = fingerprint(seed_raw, bank_config)
    seed = json.loads(seed_raw)
    started = time.monotonic()

    locked = conn.execute("SELECT pg_try_advisory_lock(%s)", (_BUILD_LOCK,)).fetchone()
    if not (locked and locked[0]):
        raise SeedBankError("another seed bank build is running")
    try:
        if not force and is_built(conn, r, bank_id, expected):
            log.info("seed bank %s is ready and matches the seed; nothing to do", bank_id)
            return BuildResult(bank_id, expected, skipped=True)

        r.delete(seed_bank_key(bank_id))
        load_seed(conn, seed, now=now, bank_id=bank_id, state="provisioning")
        versions = seed_versions(seed, now)
        try:
            memory.delete_bank(bank_id)
            memory.create_bank(bank_id, bank_config)
            latest: dict[str, DecisionVersionText] = {}
            for i, v in enumerate(versions, 1):
                handle = memory.retain_version(bank_id, v)
                _wait_consolidated(
                    memory, bank_id, handle, poll_interval_seconds, give_up_seconds, sleep
                )
                latest[v.decision_id] = v
                log.info("seed bank %s: %d/%d %s v%d", bank_id, i, len(versions),
                         v.decision_id, v.version)  # fmt: skip
            if verify:
                check_clone(memory, bank_id, list(latest.values()), verify_bank_id)
        except MemoryLayerError as exc:
            raise SeedBankError(f"Hindsight failed while building {bank_id}: {exc}") from exc

        r.hset(
            seed_bank_key(bank_id),
            mapping={
                "fingerprint": expected,
                "load_date": now.date().isoformat(),
                "versions": len(versions),
                "built_at": datetime.now(UTC).isoformat(),
            },
        )
        conn.execute(
            "UPDATE sandboxes SET state = 'ready' WHERE bank_id = %s AND kind = 'seed'",
            (bank_id,),
        )
        return BuildResult(
            bank_id, expected, skipped=False, versions=len(versions),
            seconds=round(time.monotonic() - started, 1),
        )  # fmt: skip
    finally:
        conn.execute("SELECT pg_advisory_unlock(%s)", (_BUILD_LOCK,))


def _wait_consolidated(
    memory: MemoryLayer,
    bank_id: str,
    handle: RetainHandle,
    poll_interval_seconds: float,
    give_up_seconds: float,
    sleep: Callable[[float], None],
) -> None:
    label = f"{handle.decision_id} v{handle.version}"
    deadline = time.monotonic() + give_up_seconds
    while True:
        status = memory.evidence_for(bank_id, handle).status
        if status == "ready":
            return
        if status == "unavailable":
            raise SeedBankError(f"Hindsight could not consolidate {label} in {bank_id}")
        if time.monotonic() >= deadline:
            raise SeedBankError(f"{label} was not consolidated within {give_up_seconds}s")
        sleep(poll_interval_seconds)


def check_clone(
    memory: MemoryLayer,
    bank_id: str,
    latest: list[DecisionVersionText],
    clone_id: str | None = None,
) -> None:
    """Spike S7 on the built bank: a clone exists, recalls the seed's decisions, and is removed.

    Recall is asked for three decisions (the first, middle and last retained), each by its ID
    and current text.
    """
    clone_id = clone_id or f"{bank_id}-check-{uuid.uuid4().hex[:12]}"
    sample = {latest[0].decision_id: latest[0], latest[-1].decision_id: latest[-1]}
    sample.setdefault(latest[len(latest) // 2].decision_id, latest[len(latest) // 2])
    try:
        memory.clone_bank(bank_id, clone_id)
        for did, v in sorted(sample.items()):
            query = f"{did} {v.text}"
            found = [c.decision_id for c in memory.recall_candidates(clone_id, query=query, k=3)]
            if did not in found:
                raise SeedBankError(f"the clone of {bank_id} does not recall {did} (got {found})")
    finally:
        memory.delete_bank(clone_id)


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(prog="python -m dv_api.seed_bank", description=__doc__)
    parser.add_argument("seed", nargs="?", type=Path, help="seed file (default: config seed.path)")
    parser.add_argument("--force", action="store_true", help="rebuild even if ready and current")
    parser.add_argument("--no-verify", action="store_true", help="skip the throwaway clone check")
    args = parser.parse_args(argv)
    try:
        config = load_config()
    except ConfigError as exc:
        sys.exit(f"Seed bank build aborted. {exc}")
    sys.exit(run(config, args.seed, force=args.force, verify=not args.no_verify))


def run(
    config: Config,
    seed_path: Path | None,
    *,
    force: bool,
    verify: bool,
    memory: MemoryLayer | None = None,
    r: redis.Redis | None = None,
) -> int:
    """The CLI's work; returns the exit status."""
    memory = memory or memory_from_config(config.hindsight)
    if not memory.ready():
        print(f"Hindsight at {config.hindsight.base_url} is not ready", file=sys.stderr)
        return 1
    seed_raw = (seed_path or Path(config.seed.path)).read_bytes()
    bank_config = BankConfig(retain_extraction_mode=config.hindsight.retain.extraction_mode)
    consolidation = config.hindsight.consolidation
    r = r or redis_client()
    with connect(autocommit=True) as conn:
        migrate(conn)
        try:
            result = build_seed_bank(
                conn,
                memory,
                r,
                seed_raw,
                now=load_moment(),
                bank_id=config.seed.seed_bank_id,
                bank_config=bank_config,
                poll_interval_seconds=consolidation.poll_interval_seconds,
                give_up_seconds=consolidation.give_up_seconds,
                force=force,
                verify=verify,
            )
        except SeedBankError as exc:
            print(f"Seed bank build failed: {exc}", file=sys.stderr)
            return 1
    if result.skipped:
        print(f"seed bank {result.bank_id} is ready and current ({result.fingerprint[:12]})")
    else:
        print(
            f"seed bank {result.bank_id} built: {result.versions} versions in {result.seconds}s"
            f" ({result.fingerprint[:12]})"
        )
    return 0


if __name__ == "__main__":
    main()
