"""S12 Recall outage fallback (seed/golden-cases.json ``scenario_cases``). Implemented by DV-030.

Steps:
    1. Make Hindsight recall fail
    2. Send G02

Expect:
    - A ghost is still created from the all_active candidate list
    - A degraded badge event is emitted
"""

import pytest


@pytest.mark.skip(reason="lands with DV-030")
def test_s12_recall_outage_fallback() -> None:
    raise NotImplementedError
