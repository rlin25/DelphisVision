"""S13 Garbage classifier output (seed/golden-cases.json ``scenario_cases``). Implemented by DV-031.

Steps:
    1. Stub the model to return prose instead of JSON

Expect:
    - Message dropped as not_decision
    - Logged, no ghost, no crash, ledger row counted
"""

import pytest


@pytest.mark.skip(reason="lands with DV-031")
def test_s13_garbage_classifier_output() -> None:
    raise NotImplementedError
