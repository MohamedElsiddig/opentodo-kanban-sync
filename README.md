# opentodo-kanban-sync

Hermes plugin that mirrors every Hermes kanban card into the OpenTodo board
**Agents → Kanban** (project `9fd31f49-0763-40b2-8cf0-dc5a08e30692`), and
completes the Hermes card when its mirrored task is ticked done in OpenTodo.

Hermes kanban stays the source of truth and the history view (every completion
stays on the board). Forward sync only reads the board DB (read-only SQLite);
reverse sync completes a card through the supported Hermes kanban API
(`hermes_cli.kanban_db.complete_task`, the same call `hermes kanban complete`
makes) — never a raw SQL write, never `force`, never a Hermes core edit.

## Directions

```
Hermes kanban card  --(forward mirror)-->  OpenTodo task (Agents -> Kanban)
  create / move section / comments / block reason / completion summary
  optional complete_on_done: tick the OpenTodo task completed

OpenTodo task ticked done  --(reverse sync)-->  Hermes card completed
  complete_task(result="Completed in OpenTodo by Mohamed (mirrored task <ot_id>)")
  skipped while the card is running; never reopens a Hermes card
```

## How it works

1. **Hooks** — `on_kanban_dispatch_tick` (once per dispatcher tick, the only
   place new cards are discovered since Hermes has no task-created hook) runs
   the full pass (forward for all cards + reverse + pruning, `budget_seconds`
   default 8 s). `kanban_task_claimed`, `kanban_task_updated`,
   `kanban_task_completed`, `kanban_task_blocked` sync only that one card
   under `hook_budget_seconds` (default 3 s), never run the reverse pass or
   pruning, and never complete a Hermes card. Completed/blocked hooks also set
   `meta.reverse_dirty` under a short state lock for the next full tick. Every
   hook swallows all errors.
2. **State** — `~/.hermes/plugin-data/opentodo-kanban-sync/state.json`
   (`Hermes board:task id` → OpenTodo task id, last status, last section,
   comment markers, pending flag, reverse flags, `gone` flag). The flock is
   only held for short loads/updates, never across MCP calls or subprocesses;
   saves merge only fields this tick changed and skip rewriting unchanged
   content. Written atomically (`tmp` + `os.replace`) with mode 0600 (log
   too; newly created parent dirs 0700). Idempotent: deterministic
   `client_request_id` (`hermes-kanban-<board>-<task>`) plus safe adoption
   when state is lost (only uncompleted OpenTodo tasks whose description
   footer `Hermes card <id>` and title both match the Hermes card; never
   title-only).
3. **Create** — every non-archived card gets an OpenTodo task in `Kanban`
   with the card title, a plain-text 800-char body excerpt redacted for
   secrets plus `Hermes card <task_id>`, and the assignee mapped from the
   Hermes profile (`default→Jarvis, alfred→Alfred, scout→Scout, scribe→Scribe,
   tutor→Tutor`; unmapped profiles stay unassigned with a one-time comment).
4. **Move** — `triage/todo/ready/scheduled → To do`, `running/review/blocked →
   In progress`, `done → Done` (sections resolved by name at runtime; the
   resolved project/section cache is reused for `project_cache_ttl_seconds`,
   default 900 s, and refreshed early on stale-scope errors).
5. **Comments** — mirrored Hermes card comments (`**author**: text`), plus
   transition comments: `Working: <profile>`, `Blocked: <reason>` once per
   distinct reason, `Review: …`, `Completed: <summary excerpt>`. All comments
   carry a deterministic UUID (`uuid5`), so the server rejects a duplicate
   with `conflict`, which is treated as "already mirrored". If a Hermes card
   is reopened (done → active), `completed`, `status:done` and `rev_done*` are
   cleared, `reopen_gen` increments, the task moves back to its column, and a
   later completion posts a new `Completed` comment (the UUID includes the
   reopen generation). OpenTodo tasks are never reopened from the forward path.

### Pacing, backoff, and project cache

Write calls are token-bucket paced by `write_calls_per_minute` (default 30)
and capped by `daily_item_limit` (default 1000 items/day), batched up to
`max_items_per_call` (default 50). The pacer is persisted in state and
reserved atomically under a short lock. A 429 / rate-limit answer records a
cooldown (`retry_after`) and short-circuits the tick; failed entries back off
exponentially from `retry_backoff_seconds` (15) up to
`retry_backoff_max_seconds` (900), ordered so one failing card cannot starve
others. The project/section cache lives in state for
`project_cache_ttl_seconds` (900).

### Pruning (full dispatch ticks)

At the end of a full tick (skipped entirely if the board DB cannot be read)
state entries for the current board are cleaned up: entries whose Hermes card
was deleted are dropped; archived-card entries older than
`prune_archived_after_seconds` (7 days) are dropped; gone entries keep at most
`max_gone_entries` (200, newest by `gone_at`) and expire after
`gone_retention_seconds` (30 days) unless the card is still on the board;
`seen` keeps the newest 40 non-comment and 80 comment markers. Removed items
are reported as `summary["pruned"]` and `pruned=N` in the log only when > 0.
Idle ticks do not rewrite state or the log.

### Done branch (forward)

Verified live on 2026-12-21: after `complete_tasks` a task disappears from
`list_tasks` (open board listing) while staying in its `Done` section when
`include_completed=True`. To keep the card visible in the Done column the
plugin therefore **moves the task to Done and posts the completion comment
without calling `complete_tasks`** by default. Set `complete_on_done: true` to
also complete the OpenTodo task (it then drops out of the open board).

### Deleted OpenTodo tasks (`gone`)

If a mirrored OpenTodo task is deleted or trashed, the MCP server answers
`not_found` (`no such task (unknown, deleted, or not visible to you); nothing
was changed`). Retrying that `ot_id` can never succeed, so the plugin marks the
state entry `gone: true`, clears `pending` and stops calling that `ot_id`
(a `done` card also gets `completed: true`). Only errors that clearly mean
"absent" (`not_found`, HTTP 404/410, "no such task" / "task not found") do
this — only task-scoped evidence (the error ids match the mapped `ot_id`, or
a task-absent error code/message) counts; scoped misses such as `project ...
not found`, `section ... not found` or `assignee ... not found` keep
`pending` and retry. Transient failures (HTTP 5xx, 429 rate limit,
transport/timeout, budget, auth) keep `pending` and retry.

A gone entry is **not** recreated just because the OpenTodo task disappeared.
Only a real Hermes-side change (status transition, title edit, or a new Hermes
comment) rebuilds the mirror as a fresh OpenTodo task (new `ot_id`, new
`client_request_id` suffix `-r<N>`, markers reset).

### Reverse sync (OpenTodo done → Hermes complete)

Enabled by default (`reverse_sync: true`). After the forward pass, the plugin
lists the mirror project including completed tasks (`list_tasks
include_completed=true` — each task carries `completed`, `completed_at`) and,
for every tracked OpenTodo task that is completed while its Hermes card is not
`done`, completes the Hermes card with result
`Completed in OpenTodo by Mohamed (mirrored task <ot_id>, <completed_at>)`
(metadata: `reverse_sync`, `opentodo_task_id`, `opentodo_completed_at`).

- **Direction / loop guard** — a plugin-driven `complete_on_done` always leaves
  the Hermes card `done` first, so it is never a reverse candidate. A tracked
  card already `done` is recorded as `rev_done` (`rev_done_reason:
  hermes_done`) without calling anything: one-shot, no duplicate completion or
  comment, no reopen.
- **Running cards are protected** — a card whose Hermes status is `running`
  (active worker claim) is never completed by the plugin and its worker is
  never killed. The plugin records `reverse_pending` (with a timestamp and
  reason) and retries on each later tick until the claim is released
  (`blocked`/`review`/`ready` → completes then; `done` → just marks `rev_done`).
- **Refusals retry** — if the kanban API refuses (e.g. a `todo` card with open
  parents), the card stays `reverse_pending` with `reverse_pending_error` and
  is retried until it can be completed.
- **After a reverse completion** the state entry is marked `rev_done`,
  `completed: true`, `last_status: done`, section `Done` so the forward pass
  does not call `complete_tasks` again, does not move the already-completed
  task and does not post a duplicate completion comment.
- **Reopening a task in OpenTodo** after it was completed leaves the Hermes
  card `done` (Hermes history is the source of truth). The plugin never
  reopens Hermes cards.
- **Comments from OpenTodo → Hermes are out of scope** and not mirrored.
- **The lifecycle hook fired by the completion is suppressed for that task id**
  so the plugin does not re-enter `reconcile()` during its own completion. The
  reverse pass runs only in the full dispatch tick (outside the state lock);
  task-scoped hooks never call the completion API.
- **Auth** — JSON-RPC error envelopes with an auth code/message or HTTP
  401/403 are treated as auth failures: one warning in the log/state, tick
  no-op, entries left untouched.

## Config (plugin.yaml / config.defaults.json)

`enabled`, `mcp_url`, `token_env` (default `MCP_OPENTODO_API_KEY`, read from
the process env or `~/.hermes/.env`), `workspace`, `project_name`,
`project_id` (optional), `section_todo`, `section_in_progress`,
`section_done`, `assignee_map`, `board`, `state_file`, `log_file`,
`budget_seconds`, `hook_budget_seconds`, `request_timeout`, `cli_timeout_seconds`,
`max_tasks_per_tick`, `complete_on_done`, `reverse_sync`,
`project_cache_ttl_seconds`, `write_calls_per_minute`, `max_items_per_call`,
`daily_item_limit`, `retry_backoff_seconds`, `retry_backoff_max_seconds`,
`prune_archived_after_seconds`, `max_gone_entries`, `gone_retention_seconds`.

No secrets in config — only the env var name.

## Manual run

```bash
python3 ~/.hermes/plugins/opentodo-kanban-sync/sync.py reconcile
python3 ~/.hermes/plugins/opentodo-kanban-sync/sync.py reconcile --task t_abc
python3 ~/.hermes/plugins/opentodo-kanban-sync/sync.py status
```

## Tests

```bash
cd ~/.hermes/plugins/opentodo-kanban-sync && uv run --with pytest pytest -q
```

Fake MCP transport + temp SQLite board + stub completion hook; covers create,
idempotent re-sync, status moves, comment dedupe, blocked once per reason,
missing token, MCP error → pending retry, auth 401 no-op, unmapped profile,
archived skip, secret redaction, deleted OpenTodo task → `gone` once / pending
cleared / no repeat call / no blind recreate (rebuilt only after a Hermes-side
change), transient error stays pending, absent-vs-transient error
classification, and reverse sync (OpenTodo-side completion completes the Hermes
card once, plugin-driven completion not re-processed, running card deferred
then completed after release, already-done no-op, refusal retry,
`reverse_sync: false` opt-out, state persistence/idempotency).
