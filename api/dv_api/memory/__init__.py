"""Memory layer boundary (contracts/hindsight-adapter.md). Import from here, not from submodules."""

from .factory import CLONE_SETTLE_SECONDS, memory_from_config
from .fake import InMemoryMemoryLayer
from .hindsight import HindsightMemoryLayer
from .protocol import (
    BankConfig,
    Candidate,
    DecisionVersionText,
    Evidence,
    LlmStats,
    MemoryLayer,
    MemoryLayerError,
    ObservationState,
    Quote,
    RetainHandle,
)

__all__ = [
    "CLONE_SETTLE_SECONDS",
    "BankConfig",
    "Candidate",
    "DecisionVersionText",
    "Evidence",
    "HindsightMemoryLayer",
    "InMemoryMemoryLayer",
    "LlmStats",
    "MemoryLayer",
    "MemoryLayerError",
    "ObservationState",
    "Quote",
    "RetainHandle",
    "memory_from_config",
]
