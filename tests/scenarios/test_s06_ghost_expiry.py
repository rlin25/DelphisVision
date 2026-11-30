"""S06 Ghost expiry (seed/golden-cases.json ``scenario_cases``). Implemented by DV-042.

Steps:
    1. Create a ghost
    2. Advance the clock past ghost_ttl_seconds and run the sweep
    3. Try to approve it

Expect:
    - ghost.expired with reason expired_never_reviewed
    - Graph unchanged
    - Approve returns 409
"""

import pytest


@pytest.mark.skip(reason="lands with DV-042")
def test_s06_ghost_expiry() -> None:
    raise NotImplementedError
