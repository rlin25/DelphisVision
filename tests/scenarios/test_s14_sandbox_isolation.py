"""S14 Sandbox isolation (seed/golden-cases.json ``scenario_cases``). Implemented by DV-041.

Steps:
    1. Visitor A approves a revision
    2. Visitor B loads /graph and listens to /events

Expect:
    - Visitor B sees no change and receives no event
"""

import pytest


@pytest.mark.skip(reason="lands with DV-041")
def test_s14_sandbox_isolation() -> None:
    raise NotImplementedError
