"""`MemoryLayer` over Hindsight's HTTP API (contracts/hindsight-adapter.md, endpoint mapping).

Standard library HTTP only. Every call has a timeout and one retry on timeout, connection
failure or 5xx; failures raise `MemoryLayerError`. 4xx is `rejected` and is not retried.
"""

from __future__ import annotations

import http.client
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from typing import Any

from .protocol import (
    DECISION_ID_RE,
    PREFIX_RE,
    BankConfig,
    Candidate,
    DecisionVersionText,
    Evidence,
    LlmStats,
    MemoryLayerError,
    ObservationState,
    Quote,
    RetainHandle,
    retain_content,
    retain_context,
    source_from_context,
    strip_prefix,
)

_DONE = frozenset({"completed", "complete", "succeeded", "success", "done", "finished"})
_FAILED = frozenset({"failed", "error", "cancelled", "canceled"})
_PENDING = frozenset({"pending", "processing", "running", "queued", "in_progress"})


class HindsightMemoryLayer:
    def __init__(
        self,
        base_url: str,
        *,
        api_key: str | None = None,
        timeout_seconds: float = 5,
        retries: int = 1,
        retain_async: bool = True,
        clone_include_data: bool = True,
        clone_include_bank_config: bool = True,
        clone_include_history: bool = True,
        clone_timeout_seconds: float = 10,
        poll_interval_seconds: float = 0.2,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._api = self.base_url + "/v1/default"
        self._api_key = api_key
        self.timeout_seconds = timeout_seconds
        self.retries = retries
        self.retain_async = retain_async
        self._clone_params = {
            "include_data": clone_include_data,
            "include_bank_config": clone_include_bank_config,
            "include_history": clone_include_history,
        }
        self.clone_timeout_seconds = clone_timeout_seconds
        self.poll_interval_seconds = poll_interval_seconds
        self._sleep = sleep

    # ------------------------------------------------------------------ HTTP

    def _request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        root: bool = False,
        ok_statuses: frozenset[int] = frozenset(),
    ) -> tuple[int, Any]:
        url = (self.base_url if root else self._api) + path
        if params:
            url += "?" + urllib.parse.urlencode(
                {k: str(v).lower() if isinstance(v, bool) else v for k, v in params.items()}
            )
        headers = {"Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"

        last: MemoryLayerError | None = None
        for _ in range(self.retries + 1):
            req = urllib.request.Request(url, data=data, method=method, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout_seconds) as resp:
                    return resp.status, _decode(resp.read())
            except urllib.error.HTTPError as e:
                payload = _error_body(e)
                if e.code in ok_statuses:
                    return e.code, payload
                if e.code < 500:
                    raise MemoryLayerError("rejected", f"{method} {path} -> {e.code}") from e
                last = MemoryLayerError("unreachable", f"{method} {path} -> {e.code}")
            except TimeoutError as e:
                last = MemoryLayerError("timeout", f"{method} {path}")
                last.__cause__ = e
            except urllib.error.URLError as e:
                kind = "timeout" if isinstance(e.reason, TimeoutError) else "unreachable"
                last = MemoryLayerError(kind, f"{method} {path}: {e.reason}")
                last.__cause__ = e
            except (OSError, http.client.HTTPException) as e:
                # Connection reset, truncated body, or a reply that is not HTTP.
                last = MemoryLayerError("unreachable", f"{method} {path}: {e}")
                last.__cause__ = e
        assert last is not None
        raise last

    # ------------------------------------------------------------------ lifecycle

    def create_bank(self, bank_id: str, config: BankConfig) -> None:
        self._request(
            "PUT",
            f"/banks/{_q(bank_id)}",
            body={
                "enable_observations": config.enable_observations,
                "observations_mission": config.observations_mission,
                "retain_extraction_mode": config.retain_extraction_mode,
            },
        )

    def clone_bank(self, source_bank_id: str, target_bank_id: str) -> None:
        _, data = self._request(
            "POST",
            f"/banks/{_q(source_bank_id)}/clone",
            params={"target_bank_id": target_bank_id, **self._clone_params},
        )
        op = _field(data, "operation_id")
        if not op:
            return  # completed synchronously
        deadline = time.monotonic() + self.clone_timeout_seconds
        while True:
            # Poll under the SOURCE bank: the target says not_found until the clone is done.
            state = self._operation_state(source_bank_id, str(op))
            if state == "completed":
                return
            if state == "failed":
                raise MemoryLayerError("rejected", f"clone {source_bank_id} -> {target_bank_id}")
            if time.monotonic() >= deadline:
                raise MemoryLayerError("timeout", f"clone {source_bank_id} -> {target_bank_id}")
            self._sleep(self.poll_interval_seconds)

    def delete_bank(self, bank_id: str) -> None:
        self._request("DELETE", f"/banks/{_q(bank_id)}", ok_statuses=frozenset({404}))

    # ------------------------------------------------------------------ writes

    def retain_version(self, bank_id: str, v: DecisionVersionText) -> RetainHandle:
        item = {
            "content": retain_content(v),
            "context": retain_context(v),
            "timestamp": _iso(v.occurred_at),
            "metadata": {"decision_id": v.decision_id, "version": str(v.version)},
        }
        _, data = self._request(
            "POST",
            f"/banks/{_q(bank_id)}/memories",
            body={"items": [item], "async": self.retain_async},
        )
        op = _field(data, "operation_id")
        if not op:
            ops = _field(data, "operation_ids")
            op = ops[0] if isinstance(ops, list) and ops else None
        return RetainHandle(
            memory_id=None,
            operation_id=str(op) if op else None,
            decision_id=v.decision_id,
            version=v.version,
        )

    # ------------------------------------------------------------------ reads

    def _recall(self, bank_id: str, query: str) -> list[dict[str, Any]]:
        _, data = self._request(
            "POST",
            f"/banks/{_q(bank_id)}/memories/recall",
            body={"query": query, "types": ["observation"]},
        )
        results = _field(data, "results")
        return [r for r in results if isinstance(r, dict)] if isinstance(results, list) else []

    def recall_candidates(self, bank_id: str, *, query: str, k: int = 3) -> list[Candidate]:
        out: list[Candidate] = []
        seen: set[str] = set()
        for item in self._recall(bank_id, query):
            did = decision_id_of(item)
            if did is None or did in seen:
                continue
            seen.add(did)
            score = item.get("score")
            out.append(
                Candidate(
                    decision_id=did,
                    score=float(score) if isinstance(score, int | float) else None,
                    rank=len(out) + 1,
                )
            )
            if len(out) >= k:
                break
        return out

    def evidence_for(self, bank_id: str, handle: RetainHandle) -> Evidence:
        """One non-blocking check; the evidence worker polls it until `ready` or it gives up."""
        if handle.operation_id:
            state = self._operation_state(bank_id, handle.operation_id)
            if state == "failed":
                return Evidence(status="unavailable")
            if state == "pending":
                return Evidence(status="gathering")

        # Read before recall and history: checked afterwards, consolidation could finish in between
        # and the old history would be reported as ready.
        pending = self._bank_has_pending(bank_id)
        matches = (
            r for r in self._recall(bank_id, handle.decision_id)
            if decision_id_of(r) == handle.decision_id
        )  # fmt: skip
        obs = next(matches, None)
        obs_id = obs.get("id") if obs else None
        if obs is None or not obs_id:
            return Evidence(status="gathering")

        _, data = self._request("GET", f"/banks/{_q(bank_id)}/memories/{_q(str(obs_id))}/history")
        entries = _history_entries(data)
        marker = f"[{handle.decision_id} v{handle.version}]"
        has_marker = any(marker in json.dumps(e) for e in entries)
        # Ready once consolidation folded this version into the observation's history, or (first
        # version of a decision, which leaves no history) once nothing is pending in the bank.
        if not has_marker and pending:
            return Evidence(status="gathering")

        entries.sort(key=lambda e: str(e.get("changed_at") or ""))
        return Evidence(
            status="ready",
            quotes=[q for e in entries for q in _quotes(e)],
            history=[
                ObservationState(str(e.get("previous_text") or ""), _parse_dt(e.get("changed_at")))
                for e in entries
            ],
            observation_id=str(obs_id),
            current_text=str(obs.get("text")) if obs.get("text") is not None else None,
        )

    def _operation_state(self, bank_id: str, operation_id: str) -> str:
        status, data = self._request(
            "GET",
            f"/banks/{_q(bank_id)}/operations/{_q(operation_id)}",
            ok_statuses=frozenset({404}),
        )
        st = str(_field(data, "status") or "").lower()
        if st in _DONE:
            return "completed"
        if st in _FAILED:
            return "failed"
        if status == 404 or st == "not_found":
            return "unknown"
        return "pending"

    def _bank_has_pending(self, bank_id: str) -> bool:
        _, data = self._request("GET", f"/banks/{_q(bank_id)}/operations")
        ops = _field(data, "operations")
        if not isinstance(ops, list):
            ops = data if isinstance(data, list) else []
        return any(
            isinstance(op, dict) and str(op.get("status", "")).lower() in _PENDING for op in ops
        )

    # ------------------------------------------------------------------ health

    def ready(self) -> bool:
        try:
            self._request("GET", "/health/ready", root=True)
        except MemoryLayerError:
            return False
        return True

    def llm_stats(self, bank_id: str) -> LlmStats:
        _, data = self._request("GET", f"/banks/{_q(bank_id)}/llm-requests/stats")
        total = success = 0
        for bucket in _field(data, "buckets") or []:
            if not isinstance(bucket, dict):
                continue
            total += int(bucket.get("total") or 0)
            statuses = bucket.get("statuses")
            if isinstance(statuses, dict):
                success += int(statuses.get("success") or 0)
        return LlmStats(total=total, success=success)


# ---------------------------------------------------------------------- response parsing


def decision_id_of(item: dict[str, Any]) -> str | None:
    """Decision ID of a recall result: `metadata.decision_id`, else the `[D-nnn vN]` prefix,
    else the context's `decision:` tag, else the first decision ID in the text."""
    meta = item.get("metadata")
    if isinstance(meta, dict) and isinstance(meta.get("decision_id"), str):
        if DECISION_ID_RE.fullmatch(meta["decision_id"]):
            return meta["decision_id"]
    text = str(item.get("text") or item.get("content") or "")
    m = PREFIX_RE.search(text)
    if m:
        return m.group(1)
    context = str(item.get("context") or "")
    for blob in (context, text):
        found = DECISION_ID_RE.search(blob)
        if found:
            return found.group(0)
    return None


def _history_entries(data: object) -> list[dict[str, Any]]:
    if isinstance(data, list):
        return [e for e in data if isinstance(e, dict)]
    entries = _field(data, "history")
    return [e for e in entries if isinstance(e, dict)] if isinstance(entries, list) else []


def _quotes(entry: dict[str, Any]) -> Iterator[Quote]:
    for fact in entry.get("source_facts") or []:
        if not isinstance(fact, dict):
            continue
        text = fact.get("text") or fact.get("content") or ""
        if text:
            yield Quote(strip_prefix(str(text)), source_from_context(fact.get("context")))


def _field(data: object, name: str) -> Any:  # noqa: ANN401 - untyped JSON
    return data.get(name) if isinstance(data, dict) else None


def _decode(raw: bytes) -> Any:  # noqa: ANN401 - untyped JSON
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


def _error_body(error: urllib.error.HTTPError) -> Any:  # noqa: ANN401 - untyped JSON
    """The status alone decides how an error is mapped, so an unreadable body is ignored.

    Always closes the response: a read that times out or is reset leaves its socket open.
    """
    try:
        with error:
            return _decode(error.read())
    except (OSError, http.client.HTTPException):
        return None


def _q(segment: str) -> str:
    return urllib.parse.quote(segment, safe="")


def _iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_dt(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
