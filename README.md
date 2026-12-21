# opentodo-kanban-sync

Hermes plugin that mirrors every Hermes kanban card into the OpenTodo board
**Agents → Kanban** (project `9fd31f49-0763-40b2-8cf0-dc5a08e30692`).

Hermes kanban stays the source of truth. The plugin only reads the board
database (read-only SQLite) and never mutates Hermes state.

## How it works

1. **Hooks** — `on_kanban_dispatch_tick` (once per dispatcher tick, the only
   place new cards are discovered since Hermes has no task-created hook),
   `kanban_task_claimed`, `kanban_task_completed`, `kanban_task_blocked`,
   `on_kanban_task_updated`. Every hook runs `reconcile()` inside a hard time
   budget (`budget_seconds`, default 8 s) and swallows all errors.
2. **State** — `~/.hermes/plugin-data/opentodo-kanban-sync/state.json`
   (`Hermes board:task id` → OpenTodo task id, last status, last section,
   comment markers, pending flag). Written atomically (`tmp` + `os.replace`)
   under an `flock`. Idempotent: deterministic `client_request_id`
   (`hermes-kanban-<board>-<task>`) plus title adoption when state is lost.
3. **Create** — every non-archived card gets an OpenTodo task in `Kanban`
   with the card title, a plain-text 800-char body excerpt redacted for
   secrets plus `Hermes card <task_id>`, and the assignee mapped from the
   Hermes profile (`default→Jarvis, alfred→Alfred, scout→Scout, scribe→Scribe,
   tutor→Tutor`; unmapped profiles stay unassigned with a one-time comment).
4. **Move** — `triage/todo/ready/scheduled → To do`, `running/review/blocked →
   In progress`, `done → Done` (sections resolved by name at runtime).
5. **Comments** — mirrored Hermes card comments (`**author**: text`), plus
   transition comments: `Working: <profile>`, `Blocked: <reason>` once per
   distinct reason, `Review: …`, `Completed: <summary excerpt>`. All comments
   carry a deterministic UUID (`uuid5`), so the server rejects a duplicate
   with `conflict`, which is treated as "already mirrored".

### Done branch

Verified live on 2026-12-21: after `complete_tasks` a task disappears from
`list_tasks` (open board listing) while staying in its `Done` section when
`include_completed=True`. To keep the card visible in the Done column the
plugin therefore **moves the task to Done and posts the completion comment
without calling `complete_tasks`** by default. Set `complete_on_done: true` to
also complete the OpenTodo task (it then drops out of the open board).

## Config (plugin.yaml / config.defaults.json)

`enabled`, `mcp_url`, `token_env` (default `MCP_OPENTODO_API_KEY`, read from
the process env or `~/.hermes/.env`), `workspace`, `project_name`,
`project_id` (optional), `section_todo`, `section_in_progress`,
`section_done`, `assignee_map`, `board`, `state_file`, `log_file`,
`budget_seconds`, `request_timeout`, `max_tasks_per_tick`, `complete_on_done`.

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

Fake MCP transport + temp SQLite board; covers create, idempotent re-sync,
status moves, comment dedupe, blocked once per reason, missing token, MCP
error → pending retry, auth 401 no-op, unmapped profile, archived skip and
secret redaction.
