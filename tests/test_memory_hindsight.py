"""HindsightMemoryLayer specifics the shared contract test does not pin: retries, error kinds,
decision ID parsing fallbacks, the clone poll, and the retain request shape."""

from __future__ import annotations

import io
import re
import socket
import threading
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime
from email.message import Message
from typing import Any

import pytest
from hindsight_stub import HindsightStub

from dv_api.memory import BankConfig, DecisionVersionText, HindsightMemoryLayer, MemoryLayerError
from dv_api.memory.hindsight import decision_id_of


@pytest.fixture
def stub() -> Iterator[HindsightStub]:
    server = HindsightStub().start()
    yield server
    server.stop()


@pytest.fixture
def layer(stub: HindsightStub) -> HindsightMemoryLayer:
    return HindsightMemoryLayer(stub.url, timeout_seconds=2, poll_interval_seconds=0)


V = DecisionVersionText(
    decision_id="D-004",
    version=3,
    text="Public launch moved to February 24.",
    team="product",
    author="P-02",
    source_message_id="1733150000.000100",
    occurred_at=datetime(2026, 10, 18, tzinfo=UTC),
)


def test_one_retry_on_5xx_then_success(stub: HindsightStub, layer: HindsightMemoryLayer) -> None:
    stub.fail_next = [503]
    layer.create_bank("dv-a", BankConfig())
    assert stub.requests.count(("PUT", "/v1/default/banks/dv-a")) == 2


def test_5xx_twice_is_unreachable(stub: HindsightStub, layer: HindsightMemoryLayer) -> None:
    stub.fail_next = [500, 502]
    with pytest.raises(MemoryLayerError) as err:
        layer.create_bank("dv-a", BankConfig())
    assert err.value.kind == "unreachable"


def test_4xx_is_rejected_without_retry(stub: HindsightStub, layer: HindsightMemoryLayer) -> None:
    with pytest.raises(MemoryLayerError) as err:
        layer.retain_version("dv-missing", V)
    assert err.value.kind == "rejected"
    assert len(stub.requests) == 1


def test_retain_sends_contract_item(stub: HindsightStub, layer: HindsightMemoryLayer) -> None:
    layer.create_bank("dv-a", BankConfig())
    handle = layer.retain_version("dv-a", V)
    assert handle.memory_id is None and handle.operation_id
    op = stub.banks["dv-a"].operations[handle.operation_id]
    [item] = op["apply"][1]
    assert item == {
        "content": "[D-004 v3] Public launch moved to February 24.",
        "context": "decision:D-004;v3;team:product;src:1733150000.000100",
        "timestamp": "2026-10-18T00:00:00Z",
        "metadata": {"decision_id": "D-004", "version": "3"},
    }


def test_clone_polls_source_until_completed(
    stub: HindsightStub, layer: HindsightMemoryLayer
) -> None:
    layer.create_bank("dv-seed", BankConfig())
    layer.clone_bank("dv-seed", "dv-visitor")
    assert "dv-visitor" in stub.banks
    polls = [p for m, p in stub.requests if "/operations/" in p]
    assert polls and all(p.startswith("/v1/default/banks/dv-seed/") for p in polls)


def test_clone_gives_up_after_timeout(stub: HindsightStub) -> None:
    slow = HindsightMemoryLayer(stub.url, clone_timeout_seconds=0, poll_interval_seconds=0)
    slow.create_bank("dv-seed", BankConfig())
    with pytest.raises(MemoryLayerError) as err:
        slow.clone_bank("dv-seed", "dv-visitor")
    assert err.value.kind == "timeout"


@pytest.mark.parametrize(
    ("item", "expected"),
    [
        ({"metadata": {"decision_id": "D-012"}, "text": "[D-004 v1] x"}, "D-012"),
        ({"metadata": {}, "text": "[D-004 v3] Public launch moved."}, "D-004"),
        ({"text": "Launch moved again", "context": "decision:D-017;v2;team:x;src:y"}, "D-017"),
        ({"text": "D-021 budget was cut"}, "D-021"),
        ({"text": "No identifier here", "metadata": {"decision_id": "launch"}}, None),
    ],
)
def test_decision_id_fallbacks(item: dict[str, object], expected: str | None) -> None:
    assert decision_id_of(item) == expected


def test_ready_reads_health_endpoint(stub: HindsightStub, layer: HindsightMemoryLayer) -> None:
    assert layer.ready() is True
    assert stub.requests[-1] == ("GET", "/health/ready")


@pytest.fixture
def raw_server() -> Iterator[Callable[[bytes], tuple[str, list[bytes]]]]:
    """Starts servers that answer every request with fixed bytes, then close the connection."""
    sockets: list[socket.socket] = []

    def start(payload: bytes) -> tuple[str, list[bytes]]:
        listener = socket.create_server(("127.0.0.1", 0))
        sockets.append(listener)
        seen: list[bytes] = []

        def serve() -> None:
            while True:
                try:
                    conn, _ = listener.accept()
                except OSError:  # listener closed at teardown
                    return
                with conn, conn.makefile("rb") as request:
                    # Read the whole request: closing with unread bytes can reset the connection.
                    head = b"".join(iter(request.readline, b"\r\n"))
                    length = re.search(rb"content-length: (\d+)", head, re.IGNORECASE)
                    seen.append(head + request.read(int(length.group(1)) if length else 0))
                    conn.sendall(payload)

        threading.Thread(target=serve, daemon=True).start()
        return f"http://127.0.0.1:{listener.getsockname()[1]}", seen

    yield start
    for listener in sockets:
        listener.close()


@pytest.mark.parametrize(
    ("payload", "kind", "attempts"),
    [
        (b'HTTP/1.1 200 OK\r\nContent-Length: 500\r\n\r\n{"res', "unreachable", 2),
        (b"HTTP/1.1 503 Down\r\nContent-Length: 500\r\n\r\n{", "unreachable", 2),
        (b"not http\r\n\r\n", "unreachable", 2),
        (b"HTTP/1.1 422 Bad\r\nContent-Length: 500\r\n\r\n{", "rejected", 1),
    ],
    ids=["truncated-200", "truncated-503", "bad-status-line", "truncated-422"],
)
def test_broken_responses_raise_memory_layer_error(
    raw_server: Callable[[bytes], tuple[str, list[bytes]]],
    payload: bytes,
    kind: str,
    attempts: int,
) -> None:
    url, seen = raw_server(payload)
    with pytest.raises(MemoryLayerError) as err:
        HindsightMemoryLayer(url, timeout_seconds=1).recall_candidates("dv-a", query="launch")
    assert err.value.kind == kind
    assert len(seen) == attempts


@pytest.mark.parametrize("failure", [ConnectionResetError, TimeoutError])
def test_error_response_is_closed_when_its_body_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch, failure: type[OSError]
) -> None:
    class BrokenBody(io.BytesIO):
        def read(self, size: int | None = -1, /) -> bytes:
            raise failure

    body = BrokenBody()

    def urlopen(req: urllib.request.Request, timeout: float) -> None:
        raise urllib.error.HTTPError(req.full_url, 422, "Bad", Message(), body)

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    with pytest.raises(MemoryLayerError) as err:
        HindsightMemoryLayer("http://hindsight.invalid").recall_candidates("dv-a", query="launch")
    assert err.value.kind == "rejected"
    assert body.closed


def test_evidence_is_not_ready_from_a_history_read_before_consolidation_finished(
    stub: HindsightStub, layer: HindsightMemoryLayer, monkeypatch: pytest.MonkeyPatch
) -> None:
    layer.create_bank("dv-a", BankConfig())
    v1 = layer.retain_version("dv-a", replace(V, version=1))
    while layer.evidence_for("dv-a", v1).status != "ready":
        pass
    handle = layer.retain_version("dv-a", replace(V, version=2))
    consolidation = handle.operation_id
    assert consolidation

    # The retain operation is done while consolidation is still pending, and consolidation
    # finishes just after the adapter has read the (still old) history.
    dispatch = stub.dispatch

    def racing(method: str, path: str, body: object) -> tuple[int, Any]:
        if path.endswith(f"/operations/{consolidation}"):
            return 200, {"operation_id": consolidation, "status": "completed"}
        response = dispatch(method, path, body)
        if path.endswith("/history"):
            stub._complete(stub.banks["dv-a"], consolidation)
        return response

    monkeypatch.setattr(stub, "dispatch", racing)
    assert layer.evidence_for("dv-a", handle).status == "gathering"
    ev = layer.evidence_for("dv-a", handle)
    assert ev.status == "ready"
    assert [q.source_message_id for q in ev.quotes] == [V.source_message_id]
    assert len(ev.history) == 1
