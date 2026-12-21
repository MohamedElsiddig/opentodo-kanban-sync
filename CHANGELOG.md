# Changelog

## 0.3.0

- Cheap per-task hooks: `reconcile(board, task_id, reverse=...)` in task-scoped
  mode syncs only that card under `hook_budget_seconds` (default 3.0), never
  runs the reverse pass or `complete_card`, and never prunes. `handle_claimed`
  and `handle_task_updated` sync one card; `handle_completed` /
  `handle_blocked` also flag `meta.reverse_dirty` and sync one card. Full
  dispatch ticks still run forward + reverse + pruning.
- State locking: the state flock is only held for short loads/mutations, never
  across MCP calls, SQLite reads, or subprocess runs. Per-entry saves use a
  field-level delta merge against the loaded baseline (concurrent changes to
  other entries/fields are preserved). Pacer tokens/day and cooldown are
  reserved and recorded atomically under the short lock.
- CLI fallback: in-process `hermes_cli.kanban_db.complete_task(..., force=False)`
  stays primary through a monkeypatchable `_load_hermes_kanban_api()` seam; the
  `hermes kanban --board <board> complete` fallback never passes `--force` and
  its timeout is `max(1.0, min(cli_timeout_seconds, remaining budget))`.
- Redaction + file modes: all error text stored in state or written to the log
  goes through `excerpt()` (secret redaction); `state.json` and `sync.log` are
  written 0600 and newly created parent dirs 0700. Unchanged state is not
  rewritten (idle ticks leave mtime untouched).
- State pruning + marker caps (full ticks only, skipped on DB read failure):
  deleted cards dropped, archived entries pruned after
  `prune_archived_after_seconds`, gone entries capped at `max_gone_entries`
  and expired after `gone_retention_seconds` unless still on the board; `seen`
  keeps newest 40 non-comment / 80 comment markers. `summary["pruned"]` added
  only when > 0 and logged as `pruned=N`.
- Safe adoption after state loss: adopts only uncompleted OpenTodo tasks whose
  description footer `Hermes card <id>` matches the card id and whose title
  matches the card title; never title-only, never completed tasks.
- Hermes card reopen: a card that goes from done back to an active status
  clears `completed`, `status:done`, and `rev_done*`, bumps a persistent
  `reopen_gen`, and syncs back to its column; the completion comment UUID
  includes the reopen generation so a second completion is posted.
- Auth detection at JSON-RPC envelope level (error code, HTTP 401/403, or
  auth-related message) reaches `_warn_auth` once and the tick is a no-op.
- Bumped plugin to 0.3.0 and added config keys `hook_budget_seconds`,
  `cli_timeout_seconds`, `prune_archived_after_seconds`, `max_gone_entries`,
  `gone_retention_seconds`.

## 0.2.1

- Deleted/trashed OpenTodo tasks no longer loop as `pending` errors: a
  `not_found` / "no such task" answer for a mapped `ot_id` marks the state entry
  `gone: true`, clears `pending` and stops retrying that `ot_id` (done cards also
  get `completed: true`). Transient errors (HTTP 5xx, 429 rate limit,
  transport/timeout, budget, auth) still keep `pending` and retry.
- A gone entry is only rebuilt as a fresh OpenTodo task when the Hermes card
  itself changes (status, title, new comment); unchanged cards are skipped.
- `summary` gains a `gone` counter, logged as `gone=N`.

## 0.2.0

- Reverse sync: ticking a mirrored task completed in OpenTodo completes the
  matching Hermes card through the supported kanban API (running cards
  deferred, refusals retried, already-done cards a no-op).

## 0.1.0

- Forward mirror of Hermes kanban cards into OpenTodo Agents → Kanban: create,
  section moves, comments, block reasons, completion summaries, optional
  `complete_on_done`.
