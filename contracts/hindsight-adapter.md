# Hindsight Adapter Contract

**Status: verified against a live server (Hindsight `latest`, LLM `claude-haiku-5-5`, spike run 20261129-005742, 28 Nov 2026). Facts below marked "measured" came from that run. Anything still marked `(?)` was not exercised; the contract test in DV-015 settles it.**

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
    memory_id: str | None   # always None on the real Hindsight server (retain returns no memory IDs, measured in the spike); the fake may set it
    operation_id: str | None  # when async
    decision_id: str        # evidence_for finds the observation by this
    version: int            # matches the [D-xxx vN] marker in history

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
| `clone_bank` | `POST /v1/default/banks/{bank_id}/clone?target_bank_id=…&include_data=true&include_bank_config=true&include_history=true` (query parameters, no body) | **Asynchronous.** Returns HTTP 202 `{operation_id, status: "pending"}`. Poll `GET /v1/default/banks/{SOURCE_bank_id}/operations/{operation_id}` (on the target it returns `not_found` until the clone is done); status goes `processing` to `completed`. Measured: about 2 s for the seed bank alone, about 7 s p95 with 5 clones at once. Recall on the clone matches the source and a write in the clone does not leak back. **Observation history is NOT carried over** (the clone's history for existing observations is empty even with `include_history=true`), and about 2 LLM calls were logged against the source around each clone. The clone also copies the source's usage ledger, so do not read a clone's `llm-requests/stats` as its own spend |
| `delete_bank` | `DELETE /v1/default/banks/{bank_id}` | Idempotent: 404 counts as success. Measured: gone in under 0.1 s. **`GET /v1/default/banks/{bank_id}` returns 405**, so check existence with `GET /v1/default/banks` (listing) |
| `retain_version` | `POST /v1/default/banks/{bank_id}/memories` with `items: [{content, context, timestamp, metadata}]` and `async: true` | `content` is the text with a bracketed prefix `[D-004 v3]`; `context` is `decision:D-004;v3;team:product;src:{source_message_id}`. Measured: a decision ID round-trips in recall results through `metadata` (use `{"decision_id": "D-004", "version": "3"}`; string values, confirm in DV-015), and the `[D-004 v3]` prefix parses reliably as a fallback. The response is `{success, bank_id, items_count, async, operation_id, operation_ids, usage}` and **carries no memory IDs**. Measured cost: about 3.4 LLM calls and about 2,650 input and 335 output tokens per retained version, the same in `verbatim` and `concise` mode (verbatim used fewer tokens) |
| `recall_candidates` | `POST /v1/default/banks/{bank_id}/memories/recall` with `query`, `types: ["observation"]` | Response `{results: [{id, text, type, entities, context, mentioned_at, document_id, …}]}`. Measured: an acceptable target was in the top 3 for 13 of 13 test messages with `observation`, `world` or both. Latency about 0.8 s alone (p95 0.87 s) but about 5 s p50 and 7 s p95 with 5 visitors at once (CPU reranking), so the caller applies `classifier.candidates.recall_timeout_seconds` and falls back to all active decisions. Unknown or non-active IDs are dropped by the caller |
| `evidence_for` | After `retain_version`, wait until the observation for that decision has a longer history (or `GET /banks/{id}/operations` shows nothing pending), then `GET .../memories/{observation_id}/history`. Find `observation_id` with a recall for the decision (`types: ["observation"]`, `metadata.decision_id`) | Measured: consolidation finishes in 0.6 to 6.5 s (median about 4 to 6 s), the same whether left automatic or triggered with `POST /consolidate`, so no explicit trigger. Do not poll `consolidated_at` on a memory ID (the retain response has none). History is a JSON array; each entry has `previous_text`, `changed_at`, `new_source_memory_ids` and `source_facts[]` (the retained text with its `[D-004 v1]` prefix, source quote and context). It carries earlier values and quotes. **Not available in cloned visitor banks for observations that existed at clone time**, so the provenance panel builds its chain from Postgres versions and quotes and shows Hindsight history only when present |
| `ready` | `GET /health/ready` | |
| `llm_stats` | `GET /v1/default/banks/{bank_id}/llm-requests/stats` | Time-bucketed: `buckets[].total`, `buckets[].statuses.success`. Sum all buckets for a bank's total. Used by the usage ledger for Hindsight's own spend |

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
status=ready       → fetch history + quotes → upsert decision_evidence → emit evidence.ready {decision_id, version, quotes, reconciled}
   or
status=unavailable (gave up, or MemoryLayerError twice) → emit evidence.unavailable {decision_id, version} → UI shows "evidence unavailable", message not lost
```

## Reconciliation check

After `ready`, the check passes when the retained memory for the current version appears among the evidence sources of the latest observation for that decision. If not, set `reconciled=false` on the evidence row and in `evidence.ready`; the UI shows a small flag and the health panel counts it. How "appears among the evidence sources" is read from the response is an S6 output.

## Open questions (Day 0)

1. Exact field names in the retain, recall, history, and clone request and response bodies.
2. Whether `clone` is fast, copies observations and history, and makes zero LLM calls.
3. Whether a decision ID can ride in a structured field or must be parsed from text.
4. Consolidation latency on the target box, and whether calling `POST .../consolidate` right after retain beats waiting for the automatic run.
