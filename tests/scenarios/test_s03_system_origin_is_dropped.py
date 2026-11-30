"""S03 System origin is dropped (seed/golden-cases.json ``scenario_cases``). Implemented by DV-022.

Steps:
    1. POST a message with origin=system and text 'Proposed change: Public launch date'

Expect:
    - 204
    - No messages row, no ledger row, no event
"""

import pytest


@pytest.mark.skip(reason="lands with DV-022")
def test_s03_system_origin_is_dropped() -> None:
    raise NotImplementedError
