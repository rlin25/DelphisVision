"""In-memory `MemoryLayer` for tests. Mirrors the measured behavior of Hindsight that callers see.

Faithful to the real server where it matters to callers:
- one observation per decision, rewritten by each retained version, with the earlier text kept in
  its history together with the source facts that changed it;
- a clone copies memories and observations but not observation history;
- `delete_bank` is idempotent; recall returns distinct decisions in rank order.

`evidence_for` follows the real adapter's check (hindsight.py): `gathering` while the retain's
own operation is pending; after that, `ready` once this version's marker is in the observation's
history, or once nothing in the bank is still pending even if the marker never appears.

Test knobs: `consolidation_polls` (how many `evidence_for` calls on a bank each pending operation
lasts; every call moves all of that bank's operations one step), `stall` (operations started or
pending while it is set do not move until it is cleared), `lose_markers` (a retain's operation
completes but the version is never folded into the observation, so its marker never appears), and
`fail` (make every call raise `MemoryLayerError` of that kind, as in an outage).
"""

from __future__ import annotations

import copy
import itertools
import re
import threading
from dataclasses import dataclass, field
from datetime import datetime

from .protocol import (
    DECISION_ID_RE,
    BankConfig,
    Candidate,
    DecisionVersionText,
    ErrorKind,
    Evidence,
    LlmStats,
    MemoryLayerError,
    ObservationState,
    Quote,
    RetainHandle,
    retain_content,
)

_WORD_RE = re.compile(r"[a-z0-9]+")
_STOPWORDS = frozenset(
    "the a an to of and or for in on at is are be it its we our let lets let's this that with by "
    "from as was were will actually back".split()
)


def _words(text: str) -> set[str]:
    return {w for w in _WORD_RE.findall(text.lower()) if w not in _STOPWORDS and len(w) > 1}


@dataclass
class _Change:
    previous_text: str
    changed_at: datetime
    facts: list[Quote]
    # Versions whose "[D-xxx vN]" marker this history entry carries: the replaced one (in
    # previous_text) and the new one (in the source fact), as on the real server.
    markers: tuple[int, int]


@dataclass
class _Operation:
    bank_id: str
    polls_left: int


@dataclass
class _Observation:
    observation_id: str
    decision_id: str
    text: str
    versions: list[DecisionVersionText] = field(default_factory=list)
    history: list[_Change] = field(default_factory=list)


@dataclass
class _Bank:
    config: BankConfig
    observations: dict[str, _Observation] = field(default_factory=dict)
    llm_calls: int = 0


class InMemoryMemoryLayer:
    def __init__(self, *, consolidation_polls: int = 0, llm_calls_per_retain: int = 3) -> None:
        self.consolidation_polls = consolidation_polls
        self.llm_calls_per_retain = llm_calls_per_retain
        self.fail: ErrorKind | None = None
        self.stall = False
        self.lose_markers = False
        self.banks: dict[str, _Bank] = {}
        self._ops: dict[str, _Operation] = {}
        self._ids = itertools.count(1)
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ helpers

    def _check(self) -> None:
        if self.fail is not None:
            raise MemoryLayerError(self.fail, "injected by InMemoryMemoryLayer.fail")

    def _bank(self, bank_id: str) -> _Bank:
        bank = self.banks.get(bank_id)
        if bank is None:
            raise MemoryLayerError("rejected", f"bank {bank_id} does not exist")
        return bank

    def _new_id(self, kind: str) -> str:
        return f"fake-{kind}-{next(self._ids)}"

    # ------------------------------------------------------------------ lifecycle

    def create_bank(self, bank_id: str, config: BankConfig) -> None:
        self._check()
        with self._lock:
            existing = self.banks.get(bank_id)
            if existing is None:
                self.banks[bank_id] = _Bank(config=config)
            else:
                existing.config = config

    def clone_bank(self, source_bank_id: str, target_bank_id: str) -> None:
        self._check()
        with self._lock:
            source = self._bank(source_bank_id)
            if target_bank_id in self.banks:
                raise MemoryLayerError("rejected", f"bank {target_bank_id} already exists")
            clone = _Bank(config=source.config, llm_calls=source.llm_calls)
            for did, obs in source.observations.items():
                copied = copy.deepcopy(obs)
                copied.history = []  # measured: observation history is not carried over
                clone.observations[did] = copied
            self.banks[target_bank_id] = clone

    def delete_bank(self, bank_id: str) -> None:
        self._check()
        with self._lock:
            self.banks.pop(bank_id, None)

    # ------------------------------------------------------------------ writes

    def retain_version(self, bank_id: str, v: DecisionVersionText) -> RetainHandle:
        self._check()
        with self._lock:
            bank = self._bank(bank_id)
            bank.llm_calls += self.llm_calls_per_retain
            if not self.lose_markers:
                self._fold(bank, v)
            op = self._new_id("op")
            # A stalled operation needs at least one step once the stall is lifted.
            polls = max(self.consolidation_polls, 1 if self.stall else 0)
            self._ops[op] = _Operation(bank_id, polls)
            return RetainHandle(None, op, decision_id=v.decision_id, version=v.version)

    def _fold(self, bank: _Bank, v: DecisionVersionText) -> None:
        obs = bank.observations.get(v.decision_id)
        content = retain_content(v)
        if obs is None:
            obs = _Observation(self._new_id("obs"), v.decision_id, content)
            bank.observations[v.decision_id] = obs
        else:
            fact = Quote(text=v.text, source_message_id=v.source_message_id)
            replaced = obs.versions[-1].version if obs.versions else v.version
            obs.history.append(_Change(obs.text, v.occurred_at, [fact], (replaced, v.version)))
            obs.text = content
        obs.versions.append(v)

    def _bank_ops(self, bank_id: str) -> list[_Operation]:
        return [op for op in self._ops.values() if op.bank_id == bank_id]

    # ------------------------------------------------------------------ reads

    def recall_candidates(self, bank_id: str, *, query: str, k: int = 3) -> list[Candidate]:
        self._check()
        with self._lock:
            bank = self._bank(bank_id)
            mentioned = set(DECISION_ID_RE.findall(query))
            q = _words(query)
            scored: list[tuple[float, int, str]] = []
            for order, (did, obs) in enumerate(bank.observations.items()):
                text = " ".join(v.text for v in obs.versions) or obs.text
                overlap = len(q & _words(text))
                score = (10.0 if did in mentioned else 0.0) + overlap
                if score > 0:
                    scored.append((score, -order, did))
            scored.sort(reverse=True)
            top = max((s for s, _, _ in scored), default=1.0)
            return [
                Candidate(decision_id=did, score=round(s / top, 4), rank=i + 1)
                for i, (s, _, did) in enumerate(scored[:k])
            ]

    def evidence_for(self, bank_id: str, handle: RetainHandle) -> Evidence:
        self._check()
        with self._lock:
            bank = self._bank(bank_id)
            own = self._ops.get(handle.operation_id) if handle.operation_id else None
            own_pending = own is not None and own.polls_left > 0
            if not self.stall:  # each check is a step of time for every operation in the bank
                for op in self._bank_ops(bank_id):
                    op.polls_left = max(op.polls_left - 1, 0)
            if own_pending:
                return Evidence(status="gathering")
            pending = any(op.polls_left > 0 for op in self._bank_ops(bank_id))
            obs = bank.observations.get(handle.decision_id)
            if obs is None:
                return Evidence(status="gathering")
            has_marker = any(handle.version in c.markers for c in obs.history)
            # As the real adapter: without the marker, ready as soon as the bank is idle. A version
            # whose marker never appears is then reported ready with the older evidence.
            if not has_marker and pending:
                return Evidence(status="gathering")
            return Evidence(
                status="ready",
                quotes=[q for change in obs.history for q in change.facts],
                history=[ObservationState(c.previous_text, c.changed_at) for c in obs.history],
                observation_id=obs.observation_id,
                current_text=obs.text,
            )

    # ------------------------------------------------------------------ health

    def ready(self) -> bool:
        return self.fail is None

    def llm_stats(self, bank_id: str) -> LlmStats:
        self._check()
        with self._lock:
            calls = self._bank(bank_id).llm_calls
            return LlmStats(total=calls, success=calls)
