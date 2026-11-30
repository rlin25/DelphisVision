"""S01 Competing revisions (seed/golden-cases.json ``scenario_cases``). Implemented by DV-041.

Steps:
    1. Message A (author 1): 'Push launch to March 3'
    2. Message B (author 2), within 60 seconds: 'Launch should move to April'
    3. Both become ghosts targeting D-004, each listing the other in competing_with
    4. Approve ghost A

Expect:
    - D-004 is at version 4 with A's text
    - Ghost B is lost_to_competing and a ghost.rejected event with that reason is emitted
      after decision.revised
    - History still shows B as a lost proposal
"""

import pytest


@pytest.mark.skip(reason="lands with DV-041")
def test_s01_competing_revisions() -> None:
    raise NotImplementedError
