"""S05 Target moved (seed/golden-cases.json ``scenario_cases``). Implemented by DV-041.

Steps:
    1. Create a ghost against D-004 at base_version 3
    2. Bump D-004 to version 4 directly in the database
    3. Approve the ghost

Expect:
    - 409
    - Ghost status target_moved
    - No new version row
"""

import pytest


@pytest.mark.skip(reason="lands with DV-041")
def test_s05_target_moved() -> None:
    raise NotImplementedError
