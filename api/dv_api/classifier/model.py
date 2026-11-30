"""The model boundary for the classifier: one request in, one text reply and its token counts out.

``classify`` depends only on the ``ModelClient`` protocol. ``AnthropicModelClient`` calls the
Messages API; ``RecordedModelClient`` replays JSON fixtures, so no test spends model tokens.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol, runtime_checkable

from dv_api.config import LlmConfig

if TYPE_CHECKING:
    import anthropic

API_KEY_ENV = "ANTHROPIC_API_KEY"

ModelErrorKind = Literal["timeout", "unreachable", "rejected", "no_key"]


class ModelCallError(Exception):
    """The call did not produce a reply (after the client's own retries). No tokens are known.

    The message never holds the key, the prompt or the visitor's text.
    """

    def __init__(self, kind: ModelErrorKind, detail: str = "") -> None:
        super().__init__(f"{kind}: {detail}" if detail else kind)
        self.kind: ModelErrorKind = kind
        self.detail = detail


@dataclass(frozen=True)
class ModelRequest:
    model: str
    system: str
    user: str  # the whole user turn, visitor text already delimited and escaped
    max_tokens: int
    message_text: str  # the raw visitor text; never sent, lets a recorded client find its fixture


@dataclass(frozen=True)
class ModelReply:
    text: str  # every text block, joined
    tokens_in: int
    tokens_out: int
    stop_reason: str | None = None


@runtime_checkable
class ModelClient(Protocol):
    def complete(self, request: ModelRequest) -> ModelReply: ...


class AnthropicModelClient:
    """The Messages API. The key comes only from ``ANTHROPIC_API_KEY`` in the environment.

    Thinking is disabled and effort is low (closed issue #21): thinking would count toward the
    200-token ``llm.max_output_tokens.classifier`` cap and could cut the JSON off. Not every model
    accepts disabled thinking, so a new ``CLASSIFIER_MODEL`` must be checked before use.
    Timeout and retries come from ``llm`` and are applied by the SDK.
    """

    def __init__(self, llm: LlmConfig, *, sdk: anthropic.Anthropic | None = None) -> None:
        self._llm = llm
        self._sdk = sdk

    def _client(self) -> anthropic.Anthropic:
        if self._sdk is None:
            import anthropic

            key = os.environ.get(API_KEY_ENV)
            if not key:
                raise ModelCallError("no_key", f"{API_KEY_ENV} is not set")
            self._sdk = anthropic.Anthropic(
                api_key=key, timeout=self._llm.timeout_seconds, max_retries=self._llm.retries
            )
        return self._sdk

    def complete(self, request: ModelRequest) -> ModelReply:
        import anthropic

        client = self._client()
        try:
            response = client.messages.create(
                model=request.model,
                max_tokens=request.max_tokens,
                system=request.system,
                messages=[{"role": "user", "content": request.user}],
                thinking={"type": "disabled"},
                output_config={"effort": "low"},
            )
        except anthropic.APITimeoutError as exc:
            raise ModelCallError("timeout", type(exc).__name__) from exc
        except anthropic.APIConnectionError as exc:
            raise ModelCallError("unreachable", type(exc).__name__) from exc
        except anthropic.APIStatusError as exc:
            raise ModelCallError("rejected", f"HTTP {exc.status_code}") from exc
        text = "".join(b.text for b in response.content if b.type == "text")
        return ModelReply(
            text=text,
            tokens_in=response.usage.input_tokens,
            tokens_out=response.usage.output_tokens,
            stop_reason=response.stop_reason,
        )


class RecordedModelClient:
    """Replays fixtures keyed by the visitor's message text, and records every request it gets.

    A fixture is a JSON object: ``{"message_text": ..., "reply": {"text": ..., "tokens_in": ...,
    "tokens_out": ..., "stop_reason": ...}}``; other keys (``case``, ``note``) are ignored.
    Unknown text raises ``KeyError`` so a missing fixture never passes silently.
    """

    def __init__(self, fixtures: Iterable[dict[str, object]]) -> None:
        self.replies: dict[str, ModelReply] = {}
        for fixture in fixtures:
            reply = fixture["reply"]
            assert isinstance(reply, dict)
            self.replies[str(fixture["message_text"])] = ModelReply(**reply)
        self.requests: list[ModelRequest] = []

    @classmethod
    def from_files(cls, *paths: Path) -> RecordedModelClient:
        return cls(json.loads(p.read_text(encoding="utf-8")) for p in paths)

    def complete(self, request: ModelRequest) -> ModelReply:
        self.requests.append(request)
        try:
            return self.replies[request.message_text]
        except KeyError:
            raise KeyError(f"no recorded reply for message {request.message_text!r}") from None
