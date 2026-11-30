"""The `MemoryLayer` protocol and its value types (contracts/hindsight-adapter.md).

Application code depends only on this module. `HindsightMemoryLayer` talks to the real server;
`InMemoryMemoryLayer` is the fake used by every test except the nightly live run.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal, Protocol, runtime_checkable

ErrorKind = Literal["timeout", "unreachable", "rejected"]
EvidenceStatus = Literal["gathering", "ready", "unavailable"]
ExtractionMode = Literal["verbatim", "concise"]

DEFAULT_MISSION = (
    "Track organizational decisions and how they changed over time. Each decision has an ID like "
    "D-004 and a version. Keep earlier states of a decision when a later version replaces it."
)

# "[D-004 v3]" prefix on retained content; the fallback when metadata does not round-trip.
PREFIX_RE = re.compile(r"\[(D-\d{3,}) v(\d+)\]")
DECISION_ID_RE = re.compile(r"\bD-\d{3,}\b")
SOURCE_RE = re.compile(r"(?:^|;)src:([^;]+)")


class MemoryLayerError(Exception):
    """Every adapter failure. `kind` is `timeout`, `unreachable` or `rejected`.

    Callers map `timeout` and `unreachable` to `message.failed` and the dead letter queue.
    """

    def __init__(self, kind: ErrorKind, detail: str = "") -> None:
        super().__init__(f"{kind}: {detail}" if detail else kind)
        self.kind: ErrorKind = kind
        self.detail = detail


@dataclass(frozen=True)
class BankConfig:
    observations_mission: str = DEFAULT_MISSION
    retain_extraction_mode: ExtractionMode = "verbatim"
    enable_observations: bool = True


@dataclass(frozen=True)
class DecisionVersionText:
    decision_id: str  # "D-004"
    version: int  # 3
    text: str  # normalized statement, one sentence
    team: str
    author: str
    source_message_id: str  # Slack ts or sim message UUID
    occurred_at: datetime

    @property
    def prefix(self) -> str:
        return f"[{self.decision_id} v{self.version}]"


@dataclass(frozen=True)
class RetainHandle:
    # Hindsight's retain response carries no memory IDs (contract, measured), so this stays None
    # for the real server.
    memory_id: str | None
    operation_id: str | None
    # Not in the contract's sketch: `evidence_for` must find the decision's observation by
    # decision ID, and the retain response gives nothing else to find it by.
    decision_id: str = ""
    version: int = 0


@dataclass(frozen=True)
class Candidate:
    decision_id: str
    score: float | None
    rank: int  # 1-based, recall order


@dataclass(frozen=True)
class Quote:
    text: str
    source_message_id: str | None


@dataclass(frozen=True)
class ObservationState:
    text: str  # what the observation said before this change
    changed_at: datetime | None


@dataclass(frozen=True)
class Evidence:
    status: EvidenceStatus
    quotes: list[Quote] = field(default_factory=list)
    history: list[ObservationState] = field(default_factory=list)  # oldest first
    observation_id: str | None = None
    current_text: str | None = None


@dataclass(frozen=True)
class LlmStats:
    total: int
    success: int


@runtime_checkable
class MemoryLayer(Protocol):
    # Bank lifecycle
    def create_bank(self, bank_id: str, config: BankConfig) -> None: ...
    def clone_bank(self, source_bank_id: str, target_bank_id: str) -> None: ...
    def delete_bank(self, bank_id: str) -> None: ...

    # Writes (only ever called after a human approval, or when building the seed bank)
    def retain_version(self, bank_id: str, v: DecisionVersionText) -> RetainHandle: ...

    # Reads
    def recall_candidates(self, bank_id: str, *, query: str, k: int = 3) -> list[Candidate]: ...
    def evidence_for(self, bank_id: str, handle: RetainHandle) -> Evidence: ...

    # Health
    def ready(self) -> bool: ...
    def llm_stats(self, bank_id: str) -> LlmStats: ...


def retain_content(v: DecisionVersionText) -> str:
    return f"{v.prefix} {v.text}"


def retain_context(v: DecisionVersionText) -> str:
    return f"decision:{v.decision_id};v{v.version};team:{v.team};src:{v.source_message_id}"


def strip_prefix(text: str) -> str:
    return PREFIX_RE.sub("", text, count=1).strip()


def source_from_context(context: str | None) -> str | None:
    if not context:
        return None
    m = SOURCE_RE.search(context)
    return m.group(1).strip() if m else None
