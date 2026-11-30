"""S16 Outbox crash recovery (seed/golden-cases.json ``scenario_cases``). Implemented by DV-023.

Steps:
    1. Approve a ghost, kill the API process after commit and before publish
    2. Restart

Expect:
    - Within outbox_sweep_seconds the event reaches the stream once
    - The client sees it once
"""

import pytest


@pytest.mark.skip(reason="lands with DV-023")
def test_s16_outbox_crash_recovery() -> None:
    raise NotImplementedError
