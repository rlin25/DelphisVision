"""DV-100: the fake and the real adapter agree on `evidence_for` for the same sequence of events.

Each scenario drives a layer through retains, stalls (another operation stays pending in the bank)
and lost markers (a retain completes but its version never reaches the observation), and records
the evidence state seen at each step. The fake and `HindsightMemoryLayer` over `hindsight_stub`
must produce the same trace.

Lost-marker behavior, as measured on both: once nothing in the bank is pending, `evidence_for`
reports `ready` for a version whose marker never appeared, with the older evidence and without the
new version's quote. The real adapter is left as is; the risk is raised for the owner separately.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass

import pytest
from hindsight_stub import HindsightStub
from test_memory_contract import seed_version

from dv_api.memory import (
    BankConfig,
    Evidence,
    HindsightMemoryLayer,
    InMemoryMemoryLayer,
    MemoryLayer,
    RetainHandle,
)

MAX_POLLS = 10


@dataclass
class Rig:
    layer: MemoryLayer
    knobs: InMemoryMemoryLayer | HindsightStub  # both carry `stall` and `lose_markers`

    def settle(self, bank: str, handle: RetainHandle) -> Evidence:
        """Poll as the evidence worker would; under a stall this stops at `gathering`."""
        ev = self.layer.evidence_for(bank, handle)
        for _ in range(MAX_POLLS):
            if ev.status != "gathering":
                break
            ev = self.layer.evidence_for(bank, handle)
        return ev


def _bank(rig: Rig) -> str:
    bank = f"dv-test-{uuid.uuid4().hex[:12]}"
    rig.layer.create_bank(bank, BankConfig())
    return bank


def first_version_waits_for_an_idle_bank(rig: Rig) -> list[str]:
    bank = _bank(rig)
    v1 = rig.layer.retain_version(bank, seed_version("D-004", 1))
    trace = [rig.settle(bank, v1).status]
    rig.knobs.stall = True
    rig.layer.retain_version(bank, seed_version("D-003", 1))
    trace.append(rig.settle(bank, v1).status)  # a first version has no marker: waits on the bank
    rig.knobs.stall = False
    trace.append(rig.settle(bank, v1).status)
    return trace


def revision_with_marker_is_ready_while_bank_is_busy(rig: Rig) -> list[str]:
    bank = _bank(rig)
    v1 = rig.layer.retain_version(bank, seed_version("D-004", 1))
    rig.settle(bank, v1)
    v2 = rig.layer.retain_version(bank, seed_version("D-004", 2, source_message_id="m-2"))
    trace = [rig.settle(bank, v2).status]
    rig.knobs.stall = True
    rig.layer.retain_version(bank, seed_version("D-003", 1))
    ev = rig.settle(bank, v2)
    trace += [ev.status, rig.settle(bank, v1).status]
    assert any(q.source_message_id == "m-2" for q in ev.quotes)
    rig.knobs.stall = False
    return trace


def lost_marker_is_ready_with_older_evidence(rig: Rig) -> list[str]:
    bank = _bank(rig)
    v1 = rig.layer.retain_version(bank, seed_version("D-004", 1))
    rig.settle(bank, v1)
    rig.knobs.lose_markers = True
    v2 = rig.layer.retain_version(bank, seed_version("D-004", 2, source_message_id="m-lost"))
    ev = rig.settle(bank, v2)
    rig.knobs.lose_markers = False
    # The evidence for v2 is silently missing: v1's text, no history, no quote from m-lost.
    assert ev.current_text is not None and ev.current_text.startswith("[D-004 v1]")
    assert ev.history == []
    assert all(q.source_message_id != "m-lost" for q in ev.quotes)
    trace = [ev.status]
    rig.knobs.stall = True
    rig.layer.retain_version(bank, seed_version("D-003", 1))
    trace.append(rig.settle(bank, v2).status)  # no marker and the bank is busy: gathering
    rig.knobs.stall = False
    trace.append(rig.settle(bank, v2).status)
    return trace


SCENARIOS = {
    first_version_waits_for_an_idle_bank: ["ready", "gathering", "ready"],
    revision_with_marker_is_ready_while_bank_is_busy: ["ready", "ready", "ready"],
    lost_marker_is_ready_with_older_evidence: ["ready", "gathering", "ready"],
}


@pytest.mark.parametrize("scenario", list(SCENARIOS), ids=lambda f: f.__name__)
def test_fake_and_real_adapter_agree(scenario: Callable[[Rig], list[str]]) -> None:
    stub = HindsightStub().start()
    try:
        real = Rig(HindsightMemoryLayer(stub.url, timeout_seconds=2, poll_interval_seconds=0), stub)
        fake_layer = InMemoryMemoryLayer(consolidation_polls=1)
        fake = Rig(fake_layer, fake_layer)
        assert scenario(fake) == scenario(real) == SCENARIOS[scenario]
    finally:
        stub.stop()
