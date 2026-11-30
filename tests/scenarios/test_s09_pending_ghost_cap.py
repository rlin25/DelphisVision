"""S09 Pending ghost cap (seed/golden-cases.json ``scenario_cases``). Implemented by DV-040.

Steps:
    1. Create 8 pending ghosts
    2. Send a 9th qualifying message

Expect:
    - Message dropped with a reply asking the visitor to review first
    - No ghost, meter not charged
"""

import pytest


@pytest.mark.skip(reason="lands with DV-040")
def test_s09_pending_ghost_cap() -> None:
    raise NotImplementedError
