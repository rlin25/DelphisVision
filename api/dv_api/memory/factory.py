"""The real `MemoryLayer`, built from the runtime config."""

import os

from dv_api.config import HindsightConfig

from .hindsight import HindsightMemoryLayer
from .metrics import InstrumentedMemoryLayer
from .protocol import MemoryLayer

# How long `clone_bank` follows a clone. Longer than any caller waits for one: a caller that gives
# up needs to know when the clone has really ended before it can delete the bank.
CLONE_SETTLE_SECONDS = 60.0


def memory_from_config(config: HindsightConfig) -> MemoryLayer:
    """The Hindsight adapter, timed for the health panel (``metrics``)."""
    adapter = HindsightMemoryLayer(
        config.base_url,
        api_key=os.environ.get("HINDSIGHT_API_KEY") or None,
        timeout_seconds=config.timeout_seconds,
        retries=config.retries,
        retain_async=config.retain.async_,
        clone_include_data=config.clone.include_data,
        clone_include_bank_config=config.clone.include_bank_config,
        clone_include_history=config.clone.include_history,
        clone_timeout_seconds=CLONE_SETTLE_SECONDS,
    )
    return InstrumentedMemoryLayer(adapter)
