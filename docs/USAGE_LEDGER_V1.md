# Usage ledger (H51) — shared reader contract

Introduced December 20, 2026 (`064dafb`, hardened through R3). One narrow
mechanism answers "what did this task cost, and is that number final?"
for every reader, independent of task state.

## What it is

`TaskStore` keeps a `usage` table with one row per
**(task, attempt, logical provider request)**. A row is written *at the
return of the provider call* — before cancellation, deadline, or
validation can discard the answer — and refreshed once after the run to
attach settled action IDs.

| Field | Meaning |
|---|---|
| `tokens` | Reported cost, or null when the provider reported none |
| `unknown` | True when a completed reply carried no usage figures |
| `actions` | Settled action IDs that request's work settled (references, never payloads) |

Cost fields **freeze at the first write**: replaying a record refreshes
references only. A repeated replay can never double-charge.

Claims, drafts, answers, and state transitions are never part of the
ledger. A cancelled task therefore keeps its cost while its discarded
draft stays out of both task and checkpoint.

## Pending markers and incomplete totals

Before an attempt dispatches, the worker marks the attempt pending. The
marker is cleared only when every expected `(attempt, request)` pair is
actually present in the ledger. While it stands, readers see:

- `task['usage']['incomplete'] is True` — the subtotal is a known lower
  bound, never a silently cheap final total;
- `task['usage']['pending_attempts']` — which attempts are unreconciled.

This is the OpenAI-Agents-SDK distinction between partial and complete
totals, applied to interrupted storage; terminal task state is never
changed by the ledger.

## Reader rule (canonical)

1. **Cost and action references:** read `task['usage']` (derived from
   the ledger at every `get()`; never persisted into the task payload).
   `result['stats']` inside a task payload is a per-run snapshot and
   may predate the final metered replies — it is display data, not the
   ledger.
2. **Finality:** `incomplete is False` means every recorded request
   reconciled; `True` means treat `tokens` as a lower bound.
3. **Replay:** `record_usage(task, attempt, request, tokens=…, actions=…)`
   is idempotent; replay a missing record as often as needed.
4. **Recovery never re-issues tools.** Restoring ledger rows is pure
   accounting; per MCP cancellation semantics the late reply itself
   stays discarded.

## Performance

`usage` is indexed by task (`usage_task`, created on every startup,
including for databases written before the index existed). Unindexed
lookups scanned the whole table — measured 2–3 orders of magnitude
slower at 50,000 rows (H53).

## Verification

- 12 parametrized interruption/write-fault cases in
  `tests/unit/test_model_routing.py` (R3 table: every lost-total case
  is visibly incomplete or fully recovered).
- `scripts/dec20r3_death_probe.py`: real child-process death
  (`os._exit`, no cleanup) at ledger writes 1/2/3, then SQLite
  recovery; run on both CI platforms.
- `tests/unit/test_usage_index_h53.py`: index presence, legacy-database
  upgrade, and a p95 timing ratio under 10% of the unindexed control.
