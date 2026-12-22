# opentodo-kanban-sync

Hermes plugin that two-way syncs Hermes kanban cards with an OpenTodo board
(**workspace → project**, both configurable; the default project name is
`Kanban`). Set `mcp_url` and `workspace` for your OpenTodo server — the plugin
ships with empty defaults and stays a logged no-op until both are configured
(see [Install and configure](AGENTS.md)).

Hermes kanban stays the source of truth and the history view (every completion
stays on the board) and wins conflicts. Forward sync reads the board DB
(read-only SQLite); every write on the Hermes side goes through the supported
Hermes kanban API (`hermes_cli.kanban_db`) or the dashboard plugin API
(`update_task` to reopen a card) — never a raw SQL write, never `force`, never
a Hermes core edit.

## Directions

```
Hermes kanban card  --(forward mirror)-->  OpenTodo task (workspace -> Kanban)
  create / one-time bootstrap backfill / move section / comments /
  block reason / completion summary / content edits (title, description,
  priority, assignee) / optional complete_on_done

OpenTodo task  --(reverse sync)-->  Hermes kanban card
  create card for assigned open task / OpenTodo-only content edits + assignee /
  OpenTodo comments / complete card on tick done / reopen card on untick of a
  reverse-completed task / one-time backfill of completed tasks
```

| Change | Hermes → OpenTodo | OpenTodo → Hermes |
|---|---|---|
| New item | Create task in the card's mapped section. | Create `ready` card for an assigned open task (`idempotency_key opentodo:<ot_id>`); unassigned tasks wait. |
| Content | `update_tasks` sends only changed title / description / priority / assignee. | Three-way merge: OpenTodo-only edits apply via `edit_task` / `reassign_task`; Hermes-only edits are left to the forward pass; if both changed a field, Hermes wins. |
| Sides | Status maps 1:1 to the eight sections; missing sections are non-fatal. | Done → complete card; Done → open untick reopens reverse-completed cards; moves among open sections are a no-op. |
| Comments | Mirrored with deterministic UUID; Hermes comments authored `opentodo` or starting `[OpenTodo]` are skipped. | Comments on mapped open tasks posted with author `opentodo`, body `[OpenTodo] <author>: <body>`. |
| Completion | Done card moves to Done + comment; `complete_on_done` completes the task; bootstrap completes done/archived tasks. | Completed task completes the card; unticking a reverse-completed task reopens it; Hermes-side completions are never reopened. |
| Deleted task | Marked `gone`, never retried. | — |

## How it works

1. **Hooks** — `on_kanban_dispatch_tick` (once per dispatcher tick, the only
   place new cards are discovered since Hermes has no task-created hook) runs
   the full pass (forward + bootstrap when not done + reverse + pruning,
   `budget_seconds` default 8 s). `kanban_task_claimed`, `kanban_task_updated`,
   `kanban_task_completed`, `kanban_task_blocked` sync only that one card
   under `hook_budget_seconds` (default 3 s), never run the reverse pass or
   pruning, and never complete a Hermes card. Completed/blocked hooks also set
   `meta.reverse_dirty` under a short state lock for the next full tick. Every
   hook swallows all errors.
2. **State** — `~/.hermes/plugin-data/opentodo-kanban-sync/state.json`
   (`Hermes board:task id` → OpenTodo task id, last status, last section,
   comment markers, pending flag, reverse flags, `gone` flag, `origin`,
   snapshots `snap` / `hsnap`, plus `ot_tasks` for OpenTodo-originated tasks and
   `meta.bootstrap` / `meta.migrations`). The flock is only held for short
   loads/updates, never across MCP calls or subprocesses; saves merge only
   fields this tick changed and skip rewriting unchanged content. Written
   atomically (`tmp` + `os.replace`) with mode 0600 (log too; newly created
   parent dirs 0700). Idempotent: deterministic `client_request_id`
   (`hermes-kanban-<board>-<task>`) plus safe adoption when state is lost (only
   uncompleted OpenTodo tasks whose description footer `Hermes card <id>` and
   title both match the Hermes card; never title-only).
3. **Bootstrap** — one-time backfill (`meta.bootstrap`) on the first full tick:
   every Hermes card, including archived, is mirrored to OpenTodo. Done and
   archived cards are completed through `complete_tasks` right after creation.
   Chunked with deterministic request ids; `meta.bootstrap.done` is only set
   once every board card is covered.
4. **Create** — every non-archived card gets an OpenTodo task in `Kanban`
   with the card title, a plain-text 800-char body excerpt redacted for
   secrets plus `Hermes card <task_id>`, the mapped priority, and the assignee
   mapped from the Hermes profile via `assignee_map` (no mapping ships in the
   defaults — e.g. `{"default": "MyAgent", "agent_a": "AgentA"}`; unmapped
   profiles stay unassigned with a one-time comment).
5. **Sections** — eight configurable sections (`section_triage`,
   `section_todo`, `section_scheduled`, `section_ready`, `section_running`,
   `section_blocked`, `section_review`, `section_done`) ordered by
   `section_order` (default `Triage, Todo, Scheduled, Ready, Running, Blocked,
   Review, Done`). Status → section is 1:1: `triage→Triage`, `todo→Todo`,
   `scheduled→Scheduled`, `ready→Ready`, `running→Running`, `blocked→Blocked`,
   `review→Review`, `done→Done`, `archived→Done`. Legacy section names are
   renamed (`To do→Todo`, `In progress→In Progress`, `In Progress→Running`) and
   a one-time migration (`meta.migrations.v041_sections`) renames stored
   `In Progress` entries and clears the cached sections so all eight sections
   re-resolve. The resolved project/section cache is reused for
   `project_cache_ttl_seconds` (default 900 s) and refreshed early on
   stale-scope errors.
6. **Content edits** — `update_tasks` sends only the fields that changed since
   the `hsnap` snapshot: title (≤500 chars, redacted), description (800-char
   body excerpt + `Hermes card <id>` footer), priority, assignee (an unmapped
   or cleared profile sends `null`). Entries carry `snap` (OpenTodo side) and
   `hsnap` (Hermes side); a successful update refreshes both and increments
   `summary["updated"]`.
7. **Comments** — Hermes card comments are mirrored as `**author**: text`,
   plus transition comments: `Working: <profile>`, `Blocked: <reason>` once per
   distinct reason, `Review: …`, `Completed: <summary excerpt>`. All Hermes-side
   comments carry a deterministic UUID (`uuid5`), so the server rejects a
   duplicate with `conflict`, which is treated as "already mirrored". Hermes
   comments authored `opentodo` or starting `[OpenTodo]` are skipped to prevent
   echo. If a Hermes card is reopened (done → active), `completed`,
   `status:done` and `rev_done*` are cleared, `reopen_gen` increments, the task
   moves back to its section, and a later completion posts a new `Completed`
   comment (the UUID includes the reopen generation). OpenTodo tasks are never
   reopened from the forward path.

### Missing project / sections

`tools/list` (cached for `project_cache_ttl_seconds`) tells the plugin whether
the server exposes `create_project` / `create_sections`. If the Kanban project
is missing and `create_project` exists, it is created once with backoff;
otherwise the tick is skipped cleanly (`project_missing`) with a warn-once log.
Missing sections are attempted with `create_sections`, then handled
non-fatally: warn once, count `summary["section_missing"]`, create the task
without a section and move it once the section exists. Entries whose recorded
section is no longer in the project are re-synced.

### Priority mapping

Hermes priorities are integers with `0` as default and higher = sooner;
OpenTodo is `1` highest .. `4` default.

| Hermes | OpenTodo |
|---|---|
| `≥3` | `1` |
| `2` | `2` |
| `1` | `3` |
| `≤0` | `4` |

Reverse mapping is the inverse: `1→3`, `2→2`, `3→1`, `4→0`.

### OpenTodo → Hermes

- **Create** — unmapped open OpenTodo tasks in the Kanban project with an agent
  assignee are created as Hermes cards through `kanban_db.create_task`
  (`created_by="opentodo"`, `workspace_kind="scratch"`,
  `idempotency_key="opentodo:<ot_id>"`, mapped priority; title ≤500 chars and
  body excerpted to 800 chars and secret-redacted like the forward mirror).
  The plugin requests a ready card (`initial_status="ready"`); the real Hermes
  API only accepts `"running"` or `"blocked"`, so when it rejects `"ready"`
  with a `ValueError` the plugin retries with `initial_status="running"`, which
  yields status `ready` when the card has no parents — the card lands `ready`
  without spawning a worker at creation. The reverse assignee map comes from
  `assignee_map`, matched case-insensitively (`MyAgent→default`,
  `AgentA→agent_a` for the example map above). Unassigned
  tasks wait. Tasks mirrored from Hermes (description footer `Hermes card
  <id>`) are skipped. Created entries have `origin: "opentodo"`; failures back
  off in `ot_tasks`.
- **Edits (three-way merge)** — base is the entry snapshots, `ot_now` comes
  from `list_tasks` + `get_task`, `hermes_now` from the card vs `hsnap`.
  OpenTodo-only changes are applied to Hermes via `edit_task` / `reassign_task`
  (reassigning a running card is deferred with backoff via `ot_pending`);
  edited bodies are excerpted to 800 chars and secret-redacted like the forward
  mirror. Hermes-only changes are left to the forward pass. If both sides
  changed the same field, Hermes wins: one warning per field per entry
  (`conflict: <key> <field> changed on both sides; Hermes wins`), counted in
  `summary["conflicts"]`, and the snapshot is reset so the forward pass
  overwrites OpenTodo.
- **Comments** — OpenTodo comments on mapped open tasks are posted to Hermes
  with author `opentodo` and body `[OpenTodo] <author>: <body>` (comment text
  excerpted to 1500 chars). Echo prevention in both directions uses per-entry
  id lists/watermarks, so a rerun does not duplicate comments.
- **Untick / reopen** — if an OpenTodo task that was completed by reverse sync
  (`rev_done_reason: reverse_completed`) is unticked, the reverse pass reopens
  the Hermes card through the dashboard plugin API (`hermes_dashboard_plugin_kanban`,
  `update_task(status="todo")`, loaded from
  `plugins/kanban/dashboard/plugin_api.py`). A running card is deferred. If
  the API is unavailable the plugin logs once and comments
  `Reopened in OpenTodo; reopen this card from the dashboard`. Hermes-origin
  completions (`hermes_done`, `complete_on_done`) are never reopened from
  OpenTodo and are logged once as `ot_untick_ignored`.
- **Section moves** — the OpenTodo **completed flag** (ticking / completing the
  task) is what triggers reverse completion; moving the task into the Done
  section alone does not complete the Hermes card. Moving a Done task's
  completed flag back to open (untick) is the reopen case above. Moves among
  open sections (Triage, Todo, Scheduled, Ready, Running, Blocked, Review),
  and moves into or out of the Done section that do not change the completed
  flag, are a documented no-op: Hermes stays authoritative, the plugin never
  fakes `running`, the no-op is logged once per entry, counted in
  `summary["section_noop"]`, and the forward pass moves the task back.
- **Backfill** — one-time migration (`meta.migrations.v040_ot_backfill`)
  creates Hermes cards for completed OpenTodo tasks that have an assigned agent
  and no `Hermes card <id>` footer, then immediately completes them via
  `complete_card` through the kanban API (result `Completed in OpenTodo by
  Mohamed (mirrored task <ot_id>, <completed_at>)`; metadata `reverse_sync`,
  `opentodo_task_id`, `opentodo_completed_at`), which minimizes the window
  where a dispatcher could race in between. Unassigned completed tasks are not
  created.
- **Schemas** — the OpenTodo MCP shapes `get_task` and `update_tasks`
  (`{"results": [{"id", "status"}]}`), `list_tasks` returning `section_id` (used
  to detect open-section moves), `include_completed` and pagination via
  `next_cursor`, and `assignee` as a plain member name are implemented against
  assumed schemas and have not been verified against a live server.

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
also complete the OpenTodo task (it then drops out of the open board). The
one-time bootstrap backfill completes done/archived cards once regardless.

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
include_completed=true` — each task carries `completed`, `completed_at`) and
completes the Hermes card for every tracked OpenTodo task that is completed
while its Hermes card is not `done`, with result
`Completed in OpenTodo by Mohamed (mirrored task <ot_id>, <completed_at>)`
(metadata: `reverse_sync`, `opentodo_task_id`, `opentodo_completed_at`).

- **Direction / loop guard** — a plugin-driven `complete_on_done` always leaves
  the Hermes card `done` first, so it is never a reverse candidate. A tracked
  card already `done` is recorded as `rev_done` (`rev_done_reason:
  hermes_done`) without calling anything: one-shot, no duplicate completion or
  comment, and never reopened from OpenTodo.
- **Running cards are protected** — a card whose Hermes status is `running`
  (active worker claim) is never completed by the plugin and its worker is
  never killed. The plugin records `reverse_pending` (with a timestamp and
  reason) and retries on each later tick until the claim is released
  (`blocked`/`review`/`ready` → completes then; `done` → just marks `rev_done`).
- **Refusals retry** — if the kanban API refuses (e.g. a `todo` card with open
  parents), the card stays `reverse_pending` with `reverse_pending_error` and
  is retried until it can be completed.
- **After a reverse completion** the state entry is marked `rev_done`
  (`rev_done_reason: reverse_completed`), `completed: true`, `last_status:
  done`, section `Done`, so the forward pass does not call `complete_tasks`
  again, does not move the already-completed task and does not post a duplicate
  completion comment. Unticking that task reopens the Hermes card (see
  OpenTodo → Hermes above); Hermes-side completions are never reopened.
- **OpenTodo-originated and completed-task backfill** work happens on full
  ticks alongside them, with the same running-card and backoff rules.
- **The lifecycle hook fired by the completion is suppressed for that task id**
  so the plugin does not re-enter `reconcile()` during its own completion. The
  reverse pass runs only in the full dispatch tick (outside the state lock);
  task-scoped hooks never call the completion API.
- **Auth** — JSON-RPC error envelopes with an auth code/message or HTTP
  401/403 are treated as auth failures: one warning in the log/state, tick
  no-op, entries left untouched.

## Config (plugin.yaml / config.defaults.json)

Two keys are **required** and have no built-in default; until both are set the
tick logs one "config incomplete" warning and does nothing:

- `mcp_url` — your OpenTodo MCP endpoint, e.g. `https://opentodo.example.com/mcp`.
- `workspace` — the OpenTodo workspace that holds the mirror board.

`assignee_map` defaults to `{}` (no personal names baked in); set it to map
your Hermes profile names to OpenTodo project member names. Step-by-step
install commands live in [AGENTS.md](AGENTS.md).

All keys (the full schema in `plugin.yaml` and `config.defaults.json`):

- Connection / mirror: `enabled`, `mcp_url`, `token_env` (default
  `MCP_OPENTODO_API_KEY`, read from the process env or `~/.hermes/.env`),
  `workspace`, `project_name`, `project_id` (optional), `board`, `state_file`,
  `log_file`.
- Sections: `section_triage`, `section_todo`, `section_scheduled`,
  `section_ready`, `section_running`, `section_blocked`, `section_review`,
  `section_done`, `section_order`.
- Mapping / behavior: `assignee_map`, `budget_seconds`, `request_timeout`,
  `hook_budget_seconds`, `max_tasks_per_tick`, `complete_on_done`,
  `reverse_sync`.
- Pacing / retries / cache: `project_cache_ttl_seconds`,
  `write_calls_per_minute`, `max_items_per_call`, `daily_item_limit`,
  `retry_backoff_seconds`, `retry_backoff_max_seconds`, `cli_timeout_seconds`.
- Pruning: `prune_archived_after_seconds`, `max_gone_entries`,
  `gone_retention_seconds`.

No secrets in config — only the env var name.

## Manual run

```bash
cd <plugin-dir>   # the directory holding sync.py, e.g. ~/.hermes/plugins/opentodo-kanban-sync
python3 sync.py reconcile
python3 sync.py reconcile --task t_abc
python3 sync.py status
```

## Tests

```bash
cd <plugin-dir> && uv run --with pytest pytest -q
```

Fake MCP transport + temp SQLite board + stub completion hook; covers forward
create, idempotent re-sync, status/section moves across the eight sections,
missing-section handling, bootstrap backfill, content edits and priority
mapping, comment dedupe, blocked once per reason, missing token, MCP error →
pending retry, auth 401 no-op, unmapped profile, archived handling, secret
redaction, deleted OpenTodo task → `gone` once / pending cleared / no repeat
call / no blind recreate, transient error classification, reverse sync
(OpenTodo-side completion completes the Hermes card once, running card deferred
then completed after release, already-done no-op, refusal retry,
`reverse_sync: false` opt-out, state persistence/idempotency), the 0.4.0
two-way cases (OpenTodo create/edit/assign/comments, three-way merge and
Hermes-wins conflicts, untick reopen, open-section no-op, one-time completed
backfill), and 0.4.1 eight-section parity (Scheduled/Running mapping, legacy
section rename, `v041_sections` state migration).
