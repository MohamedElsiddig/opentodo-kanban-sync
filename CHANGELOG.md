# Changelog

## Unreleased

- Shareable defaults: `mcp_url` and `workspace` no longer ship hard-coded and
  must be configured (`assignee_map` defaults to `{}`); until both are set the
  tick logs one "config incomplete" warning and stays a no-op. Removed
  host-specific URLs, workspace/roster names and example UUIDs from the repo.
- Added `AGENTS.md`: install, configure and verify guide for agents.

## 0.4.1

Eight-section parity with the Hermes kanban board.

- Match the Hermes kanban board's eight columns in exact order and titles:
  `Triage`, `Todo`, `Scheduled`, `Ready`, `Running`, `Blocked`, `Review`,
  `Done`. Status → section is one-to-one: `triage→Triage`, `todo→Todo`,
  `scheduled→Scheduled`, `ready→Ready`, `running→Running`, `blocked→Blocked`,
  `review→Review`, `done→Done`, `archived→Done`.
- Config: added `section_scheduled` (default `Scheduled`) and `section_running`
  (default `Running`); removed `section_in_progress`. `section_order` now
  defaults to `[Triage, Todo, Scheduled, Ready, Running, Blocked, Review,
  Done]`.
- Legacy section names are renamed: `To do→Todo`, `In progress→In Progress`,
  `In Progress→Running`. `StateStore.load` normalizes stale `In Progress`
  entry sections to `Running`.
- One-time state migration `meta.migrations.v041_sections`: renames stored
  `In Progress` entries to the configured running section and clears the
  cached project sections and `resolved_at` so all eight sections re-resolve.
- Reverse sync: moves among the open sections (`Triage`, `Todo`, `Scheduled`,
  `Ready`, `Running`, `Blocked`, `Review`) remain a documented no-op.
- Bumped the plugin to 0.4.1.

## 0.4.0

Two-way sync. Hermes kanban stays the source of truth and wins conflicts.

- Seven configurable sections (`section_triage`, `section_todo`,
  `section_ready`, `section_in_progress`, `section_blocked`, `section_review`,
  `section_done`) plus `section_order`; status → section is one-to-one:
  `triage→Triage`, `todo→Todo`, `ready→Ready`, `scheduled→Todo`,
  `running→In Progress`, `blocked→Blocked`, `review→Review`, `done→Done`,
  `archived→Done`. One-time state migration `meta.migrations.v040_sections`
  renames legacy section names (`To do→Todo`, `In progress→In Progress`) and
  resets the cached project sections.
- Capability discovery through MCP `tools/list` (cached for
  `project_cache_ttl_seconds`): a missing Kanban project or missing sections
  are auto-created with `create_project` / `create_sections` when the server
  exposes those tools (with backoff). A missing section is non-fatal: warn
  once, count `summary["section_missing"]`, create the task without a section
  and move it in once the section exists; a missing project skips the tick
  cleanly (`project_missing`).
- One-time bootstrap backfill (`meta.bootstrap`): on the first full tick every
  Hermes card (including archived) is mirrored to OpenTodo; done and archived
  cards are completed through `complete_tasks` right after creation.
  Deterministic `client_request_id` keeps it resumable, and safe adoption
  (`Hermes card <id>` footer + matching title) prevents duplicates.
- Hermes → OpenTodo content edits via `update_tasks`: only changed fields are
  sent (title, description with an 800-char excerpt + `Hermes card <id>`
  footer, priority, assignee; an unmapped assignee sends `null` to clear).
  Per-entry snapshots (`snap` for the OpenTodo side, `hsnap` for the Hermes
  side) detect content edits; `updated=N` and `summary["updated"]` track them.
- Priority mapping: Hermes 0 default, higher sooner; OpenTodo 1 highest .. 4
  default. Hermes → OpenTodo `≥3→1, 2→2, 1→3, ≤0→4`; OpenTodo → Hermes
  `1→3, 2→2, 3→1, 4→0`.
- OpenTodo → Hermes create: unmapped open OpenTodo tasks in the Kanban project
  with an agent assignee (reverse `assignee_map`, case-insensitive:
  e.g. `MyAgent→default`, `AgentA→agent_a`) create a Hermes card through
  `kanban_db.create_task`
  (`created_by="opentodo"`, `workspace_kind="scratch"`,
  `idempotency_key="opentodo:<ot_id>"`, mapped priority; title ≤500 chars,
  body excerpted to 800 chars and secret-redacted). The plugin requests a
  ready card (`initial_status="ready"`); the real Hermes API accepts only
  `"running"`/`"blocked"`, so on a `ValueError` it retries with
  `initial_status="running"`, which yields status `ready` when the card has no
  parents and spawns no worker at creation. Unassigned tasks wait; tasks
  mirrored from Hermes (footer `Hermes card <id>`) are skipped. State entries
  get `origin: "opentodo"`; failures back off in `ot_tasks`.
- OpenTodo → Hermes edits: three-way merge with the base from entry snapshots,
  OpenTodo state from `list_tasks` + `get_task`, Hermes state from the card vs
  `hsnap`. OpenTodo-only changes apply via `edit_task` / `reassign_task`
  (reassigning a running card is deferred with backoff via `ot_pending`);
  edited bodies are excerpted to 800 chars and secret-redacted like the forward
  mirror. Hermes-only changes are left to the forward pass. When both sides
  changed a field, Hermes wins: warning `conflict: <key> <field> changed on
  both sides; Hermes wins` once per field per entry, `summary["conflicts"]`,
  and the snapshot is reset so the forward pass overwrites OpenTodo.
- Comments both ways: Hermes comments are mirrored to OpenTodo as before
  (deterministic UUID; Hermes comments authored `opentodo` or starting
  `[OpenTodo]` are skipped to prevent echo). OpenTodo comments on mapped open
  tasks are posted to Hermes with author `opentodo` and body
  `[OpenTodo] <author>: <body>` (excerpted to 1500 chars). Echo prevention uses
  per-entry id lists / watermarks, so reruns do not duplicate comments.
- Untick / reopen: when an OpenTodo task completed by reverse sync
  (`rev_done_reason: reverse_completed`) is unticked, the reverse pass reopens
  the Hermes card through the dashboard plugin API
  (`hermes_dashboard_plugin_kanban`, `update_task(status="todo")`; running
  cards are deferred). If the API is unavailable it logs once and comments
  `Reopened in OpenTodo; reopen this card from the dashboard`. Hermes-side
  completions (`hermes_done` / `complete_on_done`) are never reopened from
  OpenTodo and are logged once as `ot_untick_ignored`.
- Section moves: the OpenTodo completed flag (ticking) triggers reverse
  completion / reopen; moving the task into the Done section alone does not
  complete the Hermes card. Moves among open sections (Triage, Todo, Ready, In
  Progress, Blocked, Review) are a documented no-op — Hermes stays
  authoritative, the plugin never fakes `running`, logs once per entry, counts
  `summary["section_noop"]`, and the forward pass moves the task back.
- One-time OpenTodo backfill (`meta.migrations.v040_ot_backfill`): completed
  OpenTodo tasks with an assigned agent and no Hermes footer get a Hermes card
  that is immediately completed via `complete_card` through the kanban API
  (result `Completed in OpenTodo by Mohamed (mirrored task <ot_id>,
  <completed_at>)`; metadata `reverse_sync`, `opentodo_task_id`,
  `opentodo_completed_at`). This minimizes the window where a dispatcher could
  race in between. Unassigned completed tasks are not created.
- Bumped the plugin to 0.4.0. Note: the OpenTodo MCP `get_task`, `update_tasks`
  (`{"results": [{"id", "status"}]}`), and `list_tasks` (returning `section_id`,
  `include_completed`, pagination `next_cursor`, and `assignee` as a plain
  member name) response shapes are implemented against assumed schemas and were
  not verified against a live server.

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

- Forward mirror of Hermes kanban cards into the configured OpenTodo workspace
  (project `Kanban`): create,
  section moves, comments, block reasons, completion summaries, optional
  `complete_on_done`.
