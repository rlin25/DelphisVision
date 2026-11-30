# Hindsight Adapter Contract

**Status: endpoint paths verified against Hindsight's published OpenAPI (28 Nov 2026). Request and response field shapes marked `(?)` are unverified and are the Day-0 spike's job (see `SPIKE.md`).**

Application code talks only to this interface, never to Hindsight directly. A mismatch with the real API is a one-file fix.

## Interface (Python protocol)

```python
class MemoryLayer(Protocol):
    # Bank lifecycle
    def create_bank(self, bank_id: str, config: BankConfig) -> None: ...
    def clone_bank(self, source_bank_id: str, target_bank_id: str) -> None: ...
    def delete_bank(self, bank_id: str) -> None: ...

    # Writes (only ever called after a human approval, or when building the seed bank)
    def retain_version(self, bank_id: str, v: DecisionVersionText) -> RetainHandle: ...

    # Reads
    def recall_candidates(self, bank_id: str, *, query: str, k: int = 3) -> list[Candidate]: ...
    def evidence_for(self, bank_id: str, handle: RetainHandle) -> Evidence: ...

    # Health
    def ready(self) -> bool: ...
    def llm_stats(self, bank_id: str) -> LlmStats: ...
```

```python
@dataclass
class DecisionVersionText:
    decision_id: str      # "D-004"
    version: int          # 3
    text: str             # normalized statement, one sentence
    team: str
    author: str
    source_message_id: str    # Slack ts or sim message UUID
    occurred_at: datetime

@dataclass
class RetainHandle:
    memory_id: str | None   # from the retain response (?)
    operation_id: str | None  # when async

@dataclass
class Candidate:
    decision_id: str       # always resolvable in Postgres, or dropped
    score: float | None
    rank: int

@dataclass
class Evidence:
    status: Literal["gathering", "ready", "unavailable"]
    quotes: list[Quote]        # text + source_message_id
    history: list[ObservationState]  # earlier beliefs, oldest first
```

## Endpoint mapping

| Adapter method | Hindsight call | Notes |
|---|---|---|
| `create_bank` | `PUT /v1/default/banks/{bank_id}` | Config: `enable_observations: true`, `observations_mission` (decisions and how they changed), `retain_extraction_mode` from config (`verbatim` hypothesis, S2/S3) |
| `clone_bank` | `POST /v1/default/banks/{bank_id}/clone` with `target_bank_id`, `include_data=true`, `include_bank_config=true`, `include_history=true` | Parameters confirmed; whether they go in query or body (?), speed and zero-LLM behavior (?) are S7 |
| `delete_bank` | `DELETE /v1/default/banks/{bank_id}` | Idempotent: 404 counts as success |
| `retain_version` | `POST /v1/default/banks/{bank_id}/memories` with `items: [{content, context, timestamp}]` and `async: true` | `content` is the text with a bracketed prefix `[D-004 v3]`; `context` is `decision:D-004;team:product;src:{source_message_id}`. Extra fields such as tags, metadata and `document_id` (?) are S4 |
| `recall_candidates` | `POST /v1/default/banks/{bank_id}/memories/recall` with `query`, `types: ["observation"]` (and `["world"]` as a second pass if needed) | Decision ID read from the returned context field (?) or parsed from the `[D-004 v3]` prefix. Unknown or non-active IDs are dropped by the caller |
| `evidence_for` | `GET .../memories/{memory_id}` until `consolidated_at` is set, then `GET .../memories/{memory_id}/history` | Gathering until consolidated. Response shapes (?) are S6 |
| `ready` | `GET /health/ready` | |
| `llm_stats` | `GET /v1/default/banks/{bank_id}/llm-requests/stats` | Used by the usage ledger for Hindsight's own token spend (?) |

## Rules

- **Retain only on approval** (and for the seed build). Never retain unreviewed ghosts, never retain per message. Retain and consolidation cost LLM tokens.
- `source_message_id` is the Slack message `ts` or the sim chat message UUID, so quotes trace back to a message.
- `retain_version` never blocks the graph update. It runs from a Celery task after the Postgres transaction commits.
- `recall_candidates` may only return decisions that exist in Postgres with status `active`. Everything else is discarded, then the list is truncated to `k`.
- If recall fails, times out, or yields no resolvable IDs, the caller switches to `candidates.mode: all_active` for that message (every active decision, at most 40, ordered by recall rank when available).
- Every call has a timeout (`hindsight.timeout_seconds`) and one retry. Failures raise `MemoryLayerError(kind)` where kind is `timeout`, `unreachable`, or `rejected`. Callers map `timeout` and `unreachable` to the `message.failed` event and the dead letter queue.
- A fresh bank on the current Hindsight version is required. Older banks keep superseded values in recall because consolidation only picks up facts whose `consolidated_at` is null.
- Bank IDs are `{bank_prefix}{sandbox_id}`. Never accept a bank ID from a client.

## Evidence lifecycle

```
retain_version → RetainHandle
   ↓ (Celery poll every consolidation.poll_interval_seconds, up to give_up_seconds)
status=gathering   (consolidated_at null)
   ↓
status=ready       → fetch history + quotes → upsert decision_evidence → emit evidence.ready
   or
status=unavailable (gave up, or MemoryLayerError twice) → UI shows "evidence unavailable", message not lost
```

## Reconciliation check

After `ready`, the check passes when the retained memory for the current version appears among the evidence sources of the latest observation for that decision. If not, set `reconciled=false` on the evidence row and in `evidence.ready`; the UI shows a small flag and the health panel counts it. How "appears among the evidence sources" is read from the response is an S6 output.

## Open questions (Day 0)

1. Exact field names in the retain, recall, history, and clone request and response bodies.
2. Whether `clone` is fast, copies observations and history, and makes zero LLM calls.
3. Whether a decision ID can ride in a structured field or must be parsed from text.
4. Consolidation latency on the target box, and whether calling `POST .../consolidate` right after retain beats waiting for the automatic run.
