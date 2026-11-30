"""S15 Bank expiry (seed/golden-cases.json ``scenario_cases``). Implemented by DV-073.

Steps:
    1. Leave a visitor sandbox idle past idle_ttl_seconds
    2. Run the sandbox sweep

Expect:
    - Sandbox state deleted, Hindsight bank deleted, Redis stream removed
    - The same cookie then gets a fresh sandbox
"""

import pytest


@pytest.mark.skip(reason="lands with DV-073")
def test_s15_bank_expiry() -> None:
    raise NotImplementedError
