"""S07 Cancellation approval (seed/golden-cases.json ``scenario_cases``). Implemented by DV-041.

Steps:
    1. G14 becomes a ghost
    2. Approve it

Expect:
    - D-020 status withdrawn, version 2 kind withdrawn
    - The node remains in /graph with status withdrawn
    - decision.withdrawn event emitted
"""

import pytest


@pytest.mark.skip(reason="lands with DV-041")
def test_s07_cancellation_approval() -> None:
    raise NotImplementedError
