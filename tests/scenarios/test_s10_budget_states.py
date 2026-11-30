"""S10 Budget states (seed/golden-cases.json ``scenario_cases``). Implemented by DV-071.

Steps:
    1. Set per_session_usd very low
    2. Send messages until usage crosses 80 percent, then 100 percent

Expect:
    - usage.updated state near_cap then at_capacity
    - At capacity, POST /messages returns 429; viewing and review still work
"""

import pytest


@pytest.mark.skip(reason="lands with DV-071")
def test_s10_budget_states() -> None:
    raise NotImplementedError
