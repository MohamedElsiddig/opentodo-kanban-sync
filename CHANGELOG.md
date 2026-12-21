# Changelog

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
