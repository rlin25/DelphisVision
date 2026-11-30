"""S04 Simultaneous approvals (seed/golden-cases.json ``scenario_cases``). Implemented by DV-041.

Steps:
    1. Two competing ghosts on D-004
    2. Approve both at the same moment from two clients

Expect:
    - Exactly one succeeds
    - The other returns 409 and ends lost_to_competing
    - D-004 version increased by exactly 1
"""

import pytest


@pytest.mark.skip(reason="lands with DV-041")
def test_s04_simultaneous_approvals() -> None:
    raise NotImplementedError
