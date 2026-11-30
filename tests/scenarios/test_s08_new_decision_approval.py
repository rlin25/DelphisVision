"""S08 New decision approval (seed/golden-cases.json ``scenario_cases``). Implemented by DV-041.

Steps:
    1. G17 becomes a ghost
    2. Approve it

Expect:
    - Decision D-026 created at version 1
    - decision.created event with title and team
    - sandboxes.decision_seq is 26
"""

import pytest


@pytest.mark.skip(reason="lands with DV-041")
def test_s08_new_decision_approval() -> None:
    raise NotImplementedError
