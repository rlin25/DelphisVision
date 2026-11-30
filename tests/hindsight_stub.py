"""Wire-level Hindsight stand-in for tests of `HindsightMemoryLayer`.

Serves the endpoints in contracts/hindsight-adapter.md with the request and response shapes the
spike measured (run 20261129-005742) and rejects requests that stray from them with 422, so the
real adapter's HTTP code is exercised in CI without a model provider. The nightly job runs the
same contract test against a live server instead.
"""

from __future__ import annotations

import itertools
import json
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

_WORD_RE = re.compile(r"[a-z0-9]+")


def _words(text: str) -> set[str]:
    return {w for w in _WORD_RE.findall(text.lower()) if len(w) > 2}


@dataclass
class _Obs:
    id: str
    decision_id: str
    version: str
    text: str
    context: str
    sources: list[dict[str, Any]] = field(default_factory=list)  # every fact folded in
    history: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class _Bank:
    config: dict[str, Any]
    observations: dict[str, _Obs] = field(default_factory=dict)
    operations: dict[str, dict[str, Any]] = field(default_factory=dict)
    llm_total: int = 0


class HindsightStub:
    def __init__(self) -> None:
        self.banks: dict[str, _Bank] = {}
        self.requests: list[tuple[str, str]] = []
        self.fail_next: list[int] = []  # statuses to return for the next requests, in order
        self.delay_seconds = 0.0
        self.stall = False  # pending operations do not move while set
        self.lose_markers = False  # retains complete without being folded into an observation
        self._ids = itertools.count(1)
        self._lock = threading.RLock()
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def start(self) -> HindsightStub:
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    # ------------------------------------------------------------------ routing

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                pass

            def _serve(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                try:
                    body = json.loads(raw) if raw else None
                except ValueError:
                    body = "<invalid json>"
                status, payload = stub.dispatch(self.command, self.path, body)
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                try:
                    self.wfile.write(data)
                except BrokenPipeError:  # the client timed out on purpose (timeout tests)
                    pass

            do_GET = do_PUT = do_POST = do_DELETE = _serve  # noqa: N815

        return Handler

    def dispatch(self, method: str, raw_path: str, body: object) -> tuple[int, Any]:
        if self.delay_seconds:
            time.sleep(self.delay_seconds)
        with self._lock:
            self.requests.append((method, raw_path))
            if self.fail_next:
                return self.fail_next.pop(0), {"detail": "injected"}
            parts = urlsplit(raw_path)
            query = {k: v[0] for k, v in parse_qs(parts.query).items()}
            path = parts.path
            if path == "/health/ready" and method == "GET":
                return 200, {"status": "ready"}
            if path == "/v1/default/banks" and method == "GET":
                return 200, {"banks": [{"bank_id": b} for b in self.banks]}
            m = re.fullmatch(r"/v1/default/banks/([^/]+)(/.*)?", path)
            if not m:
                return 404, {"detail": "not found"}
            bank_id, rest = m.group(1), m.group(2) or ""
            return self._bank_route(method, bank_id, rest, query, body)

    def _bank_route(
        self, method: str, bank_id: str, rest: str, query: dict[str, str], body: object
    ) -> tuple[int, Any]:
        if rest == "":
            if method == "GET":
                return 405, {"detail": "Method Not Allowed"}  # measured
            if method == "PUT":
                return self._create(bank_id, body)
            if method == "DELETE":
                if self.banks.pop(bank_id, None) is None:
                    return 404, {"detail": "bank not found"}
                return 200, {"success": True}
        bank = self.banks.get(bank_id)
        if bank is None:
            return 404, {"detail": "bank not found"}
        if rest == "/clone" and method == "POST":
            return self._clone(bank_id, bank, query, body)
        if rest == "/memories" and method == "POST":
            return self._retain(bank_id, bank, body)
        if rest == "/memories/recall" and method == "POST":
            return self._recall(bank, body)
        if rest == "/operations" and method == "GET":
            self._advance(bank)
            ops = [{"id": k, "status": v["status"]} for k, v in bank.operations.items()]
            return 200, {"operations": ops}
        op = re.fullmatch(r"/operations/([^/]+)", rest)
        if op and method == "GET":
            return self._operation(bank, op.group(1))
        hist = re.fullmatch(r"/memories/([^/]+)/history", rest)
        if hist and method == "GET":
            found = next((o for o in bank.observations.values() if o.id == hist.group(1)), None)
            return (200, list(found.history)) if found else (404, {"detail": "memory not found"})
        if rest == "/llm-requests/stats" and method == "GET":
            n = bank.llm_total
            return 200, {"buckets": [{"total": n, "statuses": {"success": n}}]}
        return 404, {"detail": "not found"}

    # ------------------------------------------------------------------ handlers

    def _create(self, bank_id: str, body: object) -> tuple[int, Any]:
        allowed = {"enable_observations", "observations_mission", "retain_extraction_mode"}
        if not isinstance(body, dict) or not set(body) <= allowed:
            return 422, {"detail": "unexpected bank body"}
        if body.get("retain_extraction_mode") not in (None, "verbatim", "concise"):
            return 422, {"detail": "bad retain_extraction_mode"}
        bank = self.banks.setdefault(bank_id, _Bank(config={}))
        bank.config.update(body)
        return 200, {"bank_id": bank_id}

    def _clone(
        self, bank_id: str, bank: _Bank, query: dict[str, str], body: object
    ) -> tuple[int, Any]:
        target = query.get("target_bank_id")
        if body is not None or not target:
            return 422, {"detail": "clone takes query parameters and no body"}
        if target in self.banks:
            return 409, {"detail": "target exists"}
        clone = _Bank(config=dict(bank.config), llm_total=bank.llm_total)
        for did, o in bank.observations.items():
            clone.observations[did] = _Obs(
                f"obs-{next(self._ids)}",
                o.decision_id,
                o.version,
                o.text,
                o.context,
                list(o.sources),
                [],  # measured: history is not carried over
            )
        op = f"op-{next(self._ids)}"
        bank.operations[op] = {"status": "pending", "polls": 0, "apply": ("clone", target, clone)}
        return 202, {"operation_id": op, "status": "pending"}

    def _retain(self, bank_id: str, bank: _Bank, body: object) -> tuple[int, Any]:
        if not isinstance(body, dict) or not isinstance(body.get("items"), list):
            return 422, {"detail": "items required"}
        for item in body["items"]:
            fields = {"content", "context", "timestamp", "metadata"}
            if not isinstance(item, dict) or set(item) != fields:
                return 422, {"detail": "item fields"}
            meta = item["metadata"]
            if not isinstance(meta, dict) or not all(isinstance(v, str) for v in meta.values()):
                return 422, {"detail": "metadata values must be strings"}
            datetime.fromisoformat(item["timestamp"].replace("Z", "+00:00"))
        op = f"op-{next(self._ids)}"
        bank.operations[op] = {"status": "pending", "polls": 0, "apply": ("retain", body["items"])}
        if not body.get("async"):
            self._complete(bank, op)
        return 200, {
            "success": True, "bank_id": bank_id, "items_count": len(body["items"]),
            "async": bool(body.get("async")), "operation_id": op, "operation_ids": [op],
            "usage": {"input_tokens": 0, "output_tokens": 0},
        }  # fmt: skip

    def _recall(self, bank: _Bank, body: object) -> tuple[int, Any]:
        if not isinstance(body, dict) or not isinstance(body.get("query"), str):
            return 422, {"detail": "query required"}
        if body.get("types") != ["observation"]:
            return 422, {"detail": "adapter recalls observations only"}
        q = _words(body["query"])
        scored = []
        for o in bank.observations.values():
            text = " ".join(s["text"] for s in o.sources)
            score = len(q & _words(text)) + (5 if o.decision_id in body["query"] else 0)
            if score:
                scored.append((score, o))
        scored.sort(key=lambda s: -s[0])
        results = [
            {
                "id": o.id, "text": o.text, "type": "observation", "entities": [],
                "context": o.context, "mentioned_at": None, "document_id": None,
                "metadata": {"decision_id": o.decision_id, "version": o.version},
            }
            for _, o in scored
        ]  # fmt: skip
        return 200, {"results": results}

    def _operation(self, bank: _Bank, op_id: str) -> tuple[int, Any]:
        op = bank.operations.get(op_id)
        if op is None:
            return 404, {"status": "not_found"}
        self._advance(bank)
        return 200, {"operation_id": op_id, "status": op["status"]}

    def _advance(self, bank: _Bank) -> None:
        """Each read moves a pending operation one step: pending, then processing, then done."""
        if self.stall:
            return
        for op_id, op in bank.operations.items():
            if op["status"] == "completed":
                continue
            op["polls"] += 1
            if op["polls"] == 1:
                op["status"] = "processing"
            else:
                self._complete(bank, op_id)

    def _complete(self, bank: _Bank, op_id: str) -> None:
        op = bank.operations[op_id]
        op["status"] = "completed"
        apply = op.pop("apply", None)
        if apply is None:
            return
        if apply[0] == "clone":
            self.banks[apply[1]] = apply[2]
            return
        for item in apply[1]:
            bank.llm_total += 3
            if self.lose_markers:
                continue
            fact = {"text": item["content"], "context": item["context"]}
            did = item["metadata"]["decision_id"]
            existing = bank.observations.get(did)
            if existing is None:
                bank.observations[did] = _Obs(
                    f"obs-{next(self._ids)}", did, item["metadata"]["version"],
                    item["content"], item["context"], [fact],
                )  # fmt: skip
                continue
            existing.history.append(
                {
                    "previous_text": existing.text,
                    "changed_at": datetime.now(UTC).isoformat(),
                    "new_source_memory_ids": [f"mem-{next(self._ids)}"],
                    "source_facts": [fact],
                }
            )
            existing.text, existing.context = item["content"], item["context"]
            existing.version = item["metadata"]["version"]
            existing.sources.append(fact)
