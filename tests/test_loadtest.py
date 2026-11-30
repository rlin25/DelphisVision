"""``tools/loadtest.py`` (DV-026) against a small fake of the visitor API.

The fake speaks the contract's shapes for ``POST /session``, ``GET /events`` (SSE) and
``POST /messages``, so the script's timing, skipping and report logic run without Postgres.
The real-app smoke run is in the PR; the Contabo baseline is the owner's.
"""

import importlib.util
import json
import queue
import sys
import threading
import uuid
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import ModuleType

import pytest

TOOL = Path(__file__).resolve().parents[1] / "tools" / "loadtest.py"
PREFIX = "/delphisvision/api/v1"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("loadtest", TOOL)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["loadtest"] = module  # dataclasses resolve annotations through sys.modules
    spec.loader.exec_module(module)
    return module


loadtest = _load()


class FakeApi:
    def __init__(self, messages_status: int = 202, session_status: int = 200) -> None:
        self.messages_status = messages_status
        self.session_status = session_status
        self.streams: dict[str, queue.Queue[str | None]] = {}
        self.forwarded: list[str] = []
        self.lock = threading.Lock()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}/delphisvision/api"

    def close(self) -> None:
        for q in self.streams.values():
            q.put(None)
        self.server.shutdown()
        self.server.server_close()

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        api = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                pass

            def _json(self, status: int, body: object, cookie: str | None = None) -> None:
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                if cookie:
                    self.send_header("Set-Cookie", f"dv_session={cookie}; Path=/delphisvision")
                self.end_headers()
                self.wfile.write(data)

            def _session(self) -> str | None:
                for part in self.headers.get("Cookie", "").split(";"):
                    name, _, value = part.strip().partition("=")
                    if name == "dv_session":
                        return value
                return None

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(length) or b"{}")
                if self.path == f"{PREFIX}/session":
                    with api.lock:
                        api.forwarded.append(self.headers.get("X-Forwarded-For", ""))
                    if api.session_status != 200:
                        self._json(api.session_status, {"code": "at_capacity", "message": "busy"})
                        return
                    sid = str(uuid.uuid4())
                    with api.lock:
                        api.streams[sid] = queue.Queue()
                    prompts = {"suggested_prompts": ["Push the launch to March"]}
                    self._json(200, prompts, cookie=sid)
                elif self.path == f"{PREFIX}/messages":
                    if api.messages_status != 202:
                        self._json(api.messages_status, {"detail": "Not Found"})
                        return
                    assert body["origin"] == "external" and body["source"] == "sim"
                    stream = api.streams[self._session() or ""]
                    self._json(202, {"message_id": str(uuid.uuid4()), "status": "queued"})
                    stream.put(json.dumps({"type": "ghost.proposed"}))
                else:
                    self._json(404, {"detail": "Not Found"})

            def do_GET(self) -> None:  # noqa: N802
                stream = api.streams.get(self._session() or "")
                if self.path != f"{PREFIX}/events" or stream is None:
                    self._json(404, {"code": "not_found", "message": "no session"})
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(b"id: 0-0\nretry: 2000\n\n")
                self.wfile.flush()
                seq = 0
                while (item := stream.get()) is not None:
                    seq += 1
                    try:
                        self.wfile.write(f"id: {seq}-0\ndata: {item}\n\n".encode())
                        self.wfile.flush()
                    except OSError:
                        return

        return Handler


@pytest.fixture
def fake() -> Iterator[FakeApi]:
    api = FakeApi()
    yield api
    api.close()


def _args(base_url: str, *extra: str) -> list[str]:
    return [
        "--base-url", base_url, "--visitors", "3", "--messages", "2", "--interval", "0.05",
        "--hold", "0", "--event-timeout", "5", "--timeout", "5", *extra,
    ]  # fmt: skip


def test_five_visitors_report_p50_p95_and_event_latency(fake: FakeApi) -> None:
    args = loadtest.parse_args(_args(fake.base_url, "--visitors", "5", "--forwarded-for"))
    report, out = loadtest.run(args)
    assert out.errors == []
    assert len(out.session.samples) == 5
    assert len(out.stream.samples) == 5
    assert len(out.message.samples) == 10
    assert len(out.event.samples) == 10
    assert out.event_types == {"ghost.proposed": 10}
    assert len(set(fake.forwarded)) == 5  # one address per visitor
    assert "| session ready (POST /session) | 5 |" in report
    assert "| event latency (POST to next event) | 10 |" in report
    assert "p50 | p95" in report


def test_missing_messages_route_is_skipped_not_failed() -> None:
    api = FakeApi(messages_status=404)
    try:
        report, out = loadtest.run(loadtest.parse_args(_args(api.base_url)))
    finally:
        api.close()
    assert out.errors == []
    assert out.message.outcomes == {"skipped (HTTP 404)": 3}
    assert out.event.outcomes == {"skipped": 3}
    assert "skipped, not failed" in report
    assert len(out.session.samples) == 3


def test_refused_session_is_an_error() -> None:
    api = FakeApi(session_status=429)
    try:
        report, out = loadtest.run(loadtest.parse_args(_args(api.base_url)))
    finally:
        api.close()
    assert out.session.outcomes == {"HTTP 429": 3}
    assert len(out.errors) == 3
    assert "HTTP 429" in report


def test_memory_from_pid_is_reported(fake: FakeApi) -> None:
    import os

    args = loadtest.parse_args(_args(fake.base_url, "--pid", str(os.getpid())))
    report, _ = loadtest.run(args)
    assert f"| pid {os.getpid()} |" in report
    assert "| **total** |" in report


def test_docker_stats_parsing() -> None:
    lines = "\n".join(
        json.dumps(row)
        for row in (
            {"Name": "dv-api-1", "MemUsage": "512.5MiB / 7.6GiB", "CPUPerc": "12.30%"},
            {"Name": "dv-hindsight-1", "MemUsage": "1.25GiB / 7.6GiB", "CPUPerc": "180.00%"},
            {"Name": "dv-redis-1", "MemUsage": "4kB / 7.6GiB", "CPUPerc": "--"},
        )
    )
    sample = loadtest.parse_docker_stats(lines, at=0.0)
    assert sample.by_name["dv-api-1"] == 512.5 * 1024**2
    assert sample.by_name["dv-hindsight-1"] == 1.25 * 1024**3
    assert sample.by_name["dv-redis-1"] == 4000
    assert sample.cpu == {"dv-api-1": 12.3, "dv-hindsight-1": 180.0}


def test_percentile_is_nearest_rank() -> None:
    values = [float(v) for v in range(1, 21)]
    assert loadtest.percentile(values, 50) == 10.0
    assert loadtest.percentile(values, 95) == 19.0
    assert loadtest.percentile([3.0], 95) == 3.0
    assert loadtest.percentile([], 50) is None
