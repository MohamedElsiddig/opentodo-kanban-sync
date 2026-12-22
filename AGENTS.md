# AGENTS.md — install and configure `opentodo-kanban-sync`

Guide for an agent installing this Hermes plugin on a machine that already
runs Hermes Agent and an OpenTodo server. English only, copy-pasteable.

## What it does

Two-way mirror between the Hermes kanban board and an OpenTodo project:

- **Hermes → OpenTodo**: every non-archived Hermes card becomes an OpenTodo task
  (one-time bootstrap backfill includes archived cards); section moves follow
  the card status across eight configurable sections (`Triage`, `Todo`,
  `Scheduled`, `Ready`, `Running`, `Blocked`, `Review`, `Done`, 1:1 with
  Hermes status), comments and block reasons are mirrored, content edits
  (title, description, priority, assignee) sync both ways with Hermes winning
  conflicts, and an optional `complete_on_done` completes the OpenTodo task
  when the card is done.
- **OpenTodo → Hermes**: assigned open OpenTodo tasks become Hermes cards;
  OpenTodo-only edits/assignees/comments apply to Hermes; ticking a mirrored
  task done completes its Hermes card; unticking a reverse-completed task
  reopens the card. Moves among open sections are a no-op (Hermes stays
  authoritative). Deleted/trashed OpenTodo tasks are marked `gone` and never
  retried.
- **Safe defaults**: `mcp_url` and `workspace` are required with no built-in
  default — until both are set the tick logs one "config incomplete" warning
  and does nothing. `assignee_map` defaults to `{}`. Nothing writes to the
  Hermes board DB directly (supported kanban API only), and no exception
  escapes into a kanban hook.

## Prerequisites

- Hermes Agent `>= 0.23.0` with plugin support (`hermes --version`).
- An OpenTodo server and its MCP endpoint URL, e.g.
  `https://opentodo.example.com/mcp`.
- An OpenTodo account/bot token with editor access to the target workspace and
  project. Store it in `~/.hermes/.env` (Hermes home `$HERMES_HOME/.env`) as
  `MCP_OPENTODO_API_KEY=...`; multi-profile setups use each profile's own
  `.env` with its own token. Never put the token in `config.yaml`, the repo or
  the plugin state.
- Python `>= 3.9`; the plugin uses the standard library only. Tests need
  `pytest` (`uv run --with pytest pytest -q`).

## Install

1. Install the plugin (either way):

   ```bash
   hermes plugins install <git-url-or-owner/repo> --enable
   # or copy/clone the repo manually into the default directory:
   git clone <repo-url> ~/.hermes/plugins/opentodo-kanban-sync
   ```

2. Enable it if the install did not (`plugins.enabled` in
   `~/.hermes/config.yaml`):

   ```bash
   hermes plugins enable opentodo-kanban-sync
   ```

3. Put the token in the Hermes env file (do not print it back):

   ```bash
   printf 'MCP_OPENTODO_API_KEY=%s\n' "$TOKEN" >> ~/.hermes/.env
   chmod 600 ~/.hermes/.env
   ```

4. Register the OpenTodo MCP server in `~/.hermes/config.yaml` so Hermes agents
   can also call OpenTodo tools (lazy; the header references the env var, never
   the literal token):

   ```yaml
   mcp_servers:
     opentodo:
       url: https://opentodo.example.com/mcp
       headers:
         Authorization: Bearer ${MCP_OPENTODO_API_KEY}
       enabled: true
       lazy: true
   ```

5. Configure the plugin settings (`hermes config set` writes
   `plugins.entries.opentodo-kanban-sync.settings.<key>`):

   ```bash
   hermes config set plugins.entries.opentodo-kanban-sync.settings.mcp_url 'https://opentodo.example.com/mcp'
   hermes config set plugins.entries.opentodo-kanban-sync.settings.workspace 'MyWorkspace'
   hermes config set plugins.entries.opentodo-kanban-sync.settings.assignee_map '{"default": "MyAgent", "researcher": "Researcher"}'
   # optional:
   hermes config set plugins.entries.opentodo-kanban-sync.settings.complete_on_done true
   ```

   `mcp_url` and `workspace` are **required**. `assignee_map` maps Hermes
   kanban assignee profile names to OpenTodo project member names; the reverse
   map (member → Hermes profile) is derived from it, case-insensitively.
   Unmapped Hermes profiles stay unassigned with a one-time comment, and
   unmapped OpenTodo assignees are not turned into Hermes cards/reassignments.

### Settings reference

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `true` | Turn the mirror off without disabling the plugin. |
| `mcp_url` | `""` (required) | OpenTodo MCP JSON-RPC endpoint URL. |
| `token_env` | `MCP_OPENTODO_API_KEY` | Env var (process env or `~/.hermes/.env`) holding the OpenTodo token. |
| `workspace` | `""` (required) | OpenTodo workspace holding the mirror board. |
| `project_name` | `Kanban` | OpenTodo project inside the workspace. |
| `project_id` | `""` | Optional fixed project id; empty = resolve by workspace + name (cached). |
| `section_triage` | `Triage` | Section for `triage` cards. |
| `section_todo` | `Todo` | Section for `todo` cards. |
| `section_scheduled` | `Scheduled` | Section for `scheduled` cards. |
| `section_ready` | `Ready` | Section for `ready` cards. |
| `section_running` | `Running` | Section for `running` cards. |
| `section_blocked` | `Blocked` | Section for `blocked` cards. |
| `section_review` | `Review` | Section for `review` cards. |
| `section_done` | `Done` | Section for `done` and `archived` cards. |
| `section_order` | `[Triage, Todo, Scheduled, Ready, Running, Blocked, Review, Done]` | Board section order used when creating/listing sections. |
| `assignee_map` | `{}` | Hermes profile → OpenTodo member name map (reverse derived). |
| `board` | `default` | Hermes kanban board slug to mirror. |
| `state_file` | `""` | Empty = `~/.hermes/plugin-data/opentodo-kanban-sync/state.json`. |
| `log_file` | `""` | Empty = `~/.hermes/plugin-data/opentodo-kanban-sync/sync.log`. |
| `budget_seconds` | `8.0` | Time budget for one full dispatch-tick pass; unfinished work stays pending. |
| `request_timeout` | `4.0` | Per-request MCP HTTP timeout (seconds). |
| `max_tasks_per_tick` | `25` | Upper bound on cards processed per pass (oldest first). |
| `complete_on_done` | `false` | Also call `complete_tasks` when a Hermes card is done (the task leaves the open board listing; default keeps it visible in Done). |
| `reverse_sync` | `true` | Enable OpenTodo → Hermes sync. |
| `project_cache_ttl_seconds` | `900` | How long the resolved project/section cache is reused. |
| `write_calls_per_minute` | `30` | Token-bucket cap on OpenTodo write calls. |
| `max_items_per_call` | `50` | Max items batched in one write call. |
| `daily_item_limit` | `1000` | Max items written to OpenTodo per day. |
| `retry_backoff_seconds` | `15` | Base delay for a failed entry (doubles per attempt). |
| `retry_backoff_max_seconds` | `900` | Cap on the per-entry retry delay. |
| `hook_budget_seconds` | `3.0` | Time budget for a single-card task hook. |
| `cli_timeout_seconds` | `30` | Timeout for the `hermes kanban complete` CLI fallback. |
| `prune_archived_after_seconds` | `604800` | Drop state entries for cards archived longer than this (7 days). |
| `max_gone_entries` | `200` | Keep at most this many `gone` entries (newest kept). |
| `gone_retention_seconds` | `2592000` | Drop `gone` entries after this unless the card is still on the board (30 days). |

## Reload without restarting the gateway

Apply config edits to the running gateway by asking it to rediscover plugins
(no gateway restart):

```bash
PYTHONPATH=/path/to/hermes-agent python3 -c "from hermes_cli.plugins_activation import reload_running_gateway; print(reload_running_gateway())"
```

`/path/to/hermes-agent` is the directory that contains the `hermes_cli`
package (your Hermes checkout/install source). When no gateway is running the
call returns `None` and the next gateway start loads the plugin anyway; a full
`hermes gateway restart` also works but drops in-flight sessions.

## Verify

- Log: `~/.hermes/plugin-data/opentodo-kanban-sync/sync.log` shows tick lines
  with `pending=0 errors=[]` and no repeating warnings.
- State: `~/.hermes/plugin-data/opentodo-kanban-sync/state.json` exists with
  mode `0600` (`stat -c '%a' state.json`), as does `sync.log`.
- Forward smoke: create a Hermes kanban card (with an assignee mapped in
  `assignee_map`) → within a tick or two the task appears in the OpenTodo
  project, with a `Hermes card <id>` footer in the description.
- Reverse smoke: tick a mirrored OpenTodo task complete → the matching Hermes
  card becomes `done` with result
  `Completed in OpenTodo by Mohamed (mirrored task <ot_id>, <completed_at>)`.
- Manual one-shot run (optional):
  `cd ~/.hermes/plugins/opentodo-kanban-sync && python3 sync.py status` and
  `python3 sync.py reconcile`.

## Security

- The token lives only in `~/.hermes/.env` (mode `0600`); config holds only the
  env var name (`token_env`). Never commit tokens, `.env`, `state.json`,
  `sync.log` or `~/.hermes/config.yaml` to the repo.
- Plugin runtime data stays under `~/.hermes/plugin-data/opentodo-kanban-sync/`:
  `state.json` and `sync.log` are created `0600` (parent dirs `0700`), and
  stored/logged errors pass through secret redaction.
- The plugin never edits Hermes core and never writes the kanban SQLite DB
  directly; completion/reopen go through the supported kanban/dashboard APIs.

## Troubleshooting

- **Auth `401`/`403`** — wrong/missing token: check `MCP_OPENTODO_API_KEY` in
  `~/.hermes/.env` and that the account has editor access to the workspace.
  The tick logs one auth warning and no-ops.
- **HTTP `429`** — rate limited; the pacer records a cooldown and resumes
  automatically. Lower `write_calls_per_minute` / `max_items_per_call` if it
  persists.
- **`gone`** — the mirrored OpenTodo task was trashed/deleted; the plugin stops
  calling it and rebuilds only when the Hermes card really changes.
- **Missing project/section** — if the server exposes `create_project` /
  `create_sections` they are created with backoff; otherwise create the
  workspace/project/sections in OpenTodo or fix `workspace`/`project_name` /
  section names.
- **Stale section list** — cache expires after `project_cache_ttl_seconds`;
  errors also force a refresh.
- **Ticks do nothing** — check the log for "config incomplete" (set `mcp_url`
  and `workspace`) or the missing-token warning.

## Current feature set

Version 0.4.1: eight-section status parity (`Triage`, `Todo`, `Scheduled`,
`Ready`, `Running`, `Blocked`, `Review`, `Done`; `In Progress` renamed to
`Running`, one-time `v041_sections` migration), one-time bootstrap backfill
both ways, content edits with three-way merge, priorities, comments both ways,
tick-done completion, untick reopen, `gone` handling, pacing/backoff, pruning.
See `README.md` for the detailed behaviour and `CHANGELOG.md` for version
history.
