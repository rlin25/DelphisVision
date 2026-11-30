"""S11 SSE catch-up (seed/golden-cases.json ``scenario_cases``). Implemented by DV-024.

Steps:
    1. Client applies events seq 1 to 5 and disconnects
    2. Three more events occur
    3. Client reconnects with Last-Event-ID of seq 5

Expect:
    - Receives seq 6, 7, 8 exactly once, in order
"""

import pytest


@pytest.mark.skip(reason="lands with DV-024")
def test_s11_sse_catch_up() -> None:
    raise NotImplementedError
