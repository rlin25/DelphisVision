"""S02 Duplicate delivery (seed/golden-cases.json ``scenario_cases``). Implemented by DV-022.

Steps:
    1. POST the same message twice with the same transaction_id

Expect:
    - Second response is 200 with the original message_id
    - One messages row, one ghost, one model call in the ledger
"""

import pytest


@pytest.mark.skip(reason="lands with DV-022")
def test_s02_duplicate_delivery() -> None:
    raise NotImplementedError
