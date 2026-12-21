"""pytest suite for opentodo-kanban-sync core (fake MCP transport, temp SQLite board)."""

from __future__ import annotations

import json
import sqlite3
import sys
import time
from pathlib import Path

import pytest

PLUGIN_DIR = Path(__file__).resolve().parent
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

import sync  # noqa: E402

PROJECT_ID = "9fd31f49-0763-40b2-8cf0-dc5a08e30692"
TODO_ID = "79ffb24c-3075-45d8-a928-32cad9032a95"
IN_PROGRESS_ID = "930fab4c-b1c4-4e03-85c8-714b0fccf00e"
DONE_ID = "83dccedf-d9cd-4894-a730-4d32c857082a"
TOKEN = "test-token-0123456789abcdef"


class FakeMcp:
    """In-memory OpenTodo MCP stub recording every tool call."""

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.tasks: dict[str, dict] = {}
        self.comments: dict[str, dict] = {}
        self.request_ids: dict[str, str] = {}
        self.fail_next: Exception | None = None
        self.fail_tools: dict[str, Exception] = {}
        self.absent: set[str] = set()
        self.section_ids: dict[str, str] = {
            "To do": TODO_ID,
            "In progress": IN_PROGRESS_ID,
            "Done": DONE_ID,
        }
        self.fail_create_titles: set[str] = set()
        self.fail_move_ids: set[str] = set()
        self.fail_complete_ids: set[str] = set()
        self._seq = 0

    def delete_task(self, ot_id: str) -> None:
        """Simulate the mirrored OpenTodo task being trashed/deleted."""
        self.tasks.pop(ot_id, None)
        self.absent.add(ot_id)

    def _require_present(self, ids: list[str]) -> None:
        for tid in ids:
            if tid in self.absent:
                raise sync.McpError(
                    "no such task (unknown, deleted, or not visible to you); nothing was changed",
                    code="not_found",
                    payload={"error": "not_found", "ids": [tid]},
                )

    def tool_calls(self, name: str) -> list[dict]:
        return [args for n, args in self.calls if n == name]

    def call_tool(self, name: str, arguments: dict) -> dict:
        if self.fail_next is not None:
            exc = self.fail_next
            self.fail_next = None
            raise exc
        if name in self.fail_tools:
            raise self.fail_tools.pop(name)
        self.calls.append((name, arguments))
        if name == "list_projects":
            return {
                "projects": [
                    {
                        "id": PROJECT_ID,
                        "workspace_id": "ws-1",
                        "untrusted_text": {"name": "Kanban"},
                        "sections": [
                            {"id": sid, "untrusted_text": {"name": sec_name}}
                            for sec_name, sid in self.section_ids.items()
                        ],
                    }
                ]
            }
        if name == "list_tasks":
            out = []
            for tid, t in self.tasks.items():
                if t.get("completed") and not arguments.get("include_completed"):
                    continue
                out.append(
                    {
                        "id": tid,
                        "section_id": t["section_id"],
                        "untrusted_text": {
                            "title": t["title"],
                            "description": t.get("description", ""),
                        },
                        "completed": bool(t.get("completed")),
                        "completed_at": t.get("completed_at"),
                    }
                )
            return {"tasks": out}
        if name == "create_tasks":
            out = []
            items = arguments["items"]
            for idx, item in enumerate(items):
                rid = arguments.get("client_request_id")
                rid_key = f"{rid}#{idx}" if rid and len(items) > 1 else rid
                if rid_key and rid_key in self.request_ids:
                    out.append({"id": self.request_ids[rid_key], "status": "already"})
                    continue
                if item.get("title") in self.fail_create_titles:
                    out.append({"error": "item rejected"})
                    continue
                self._seq += 1
                tid = f"ot-{self._seq}"
                self.tasks[tid] = {
                    "id": tid,
                    "title": item["title"],
                    "description": item.get("description", ""),
                    "project_id": item.get("project_id"),
                    "section_id": item.get("section_id"),
                    "assignee": item.get("assignee"),
                    "completed": False,
                }
                if rid_key:
                    self.request_ids[rid_key] = tid
                out.append({"id": tid, "status": "created"})
            return {"changed": len(out), "results": out}
        if name == "move_tasks":
            self._require_present(arguments["ids"])
            results = []
            changed = 0
            for tid in arguments["ids"]:
                if tid in self.fail_move_ids:
                    results.append({"id": tid, "error": "move rejected"})
                    continue
                self.tasks[tid]["section_id"] = arguments.get("section_id")
                self.tasks[tid]["project_id"] = arguments.get("project_id")
                changed += 1
                results.append({"id": tid, "status": "moved"})
            return {"changed": changed, "results": results}
        if name == "complete_tasks":
            self._require_present(arguments["ids"])
            results = []
            changed = 0
            for tid in arguments["ids"]:
                if tid in self.fail_complete_ids:
                    results.append({"id": tid, "error": "complete rejected"})
                    continue
                self.tasks[tid]["completed"] = True
                self.tasks[tid]["completed_at"] = "2026-12-21T12:00:00Z"
                changed += 1
                results.append({"id": tid, "status": "completed"})
            return {"changed": changed, "results": results}
        if name == "add_comment":
            self._require_present([arguments["task_id"]])
            cid = arguments.get("id") or f"c-{self._seq}-{len(self.comments)}"
            if cid in self.comments:
                raise sync.McpError(
                    "the id you chose is already used; nothing was created",
                    code="conflict",
                    payload={"error": "conflict", "id": cid},
                )
            self.comments[cid] = {
                "id": cid,
                "task_id": arguments["task_id"],
                "body": arguments["body"],
            }
            return {"changed": 1, "results": [{"id": cid, "status": "created"}]}
        raise AssertionError(f"unexpected tool {name}")

    def comments_for(self, task_id: str) -> list[str]:
        return [c["body"] for c in self.comments.values() if c["task_id"] == task_id]

    def section_name(self, task_id: str) -> str:
        sec = self.tasks[task_id]["section_id"]
        for name, sid in self.section_ids.items():
            if sid == sec:
                return name
        return str(sec)


def make_db(tmp_path: Path) -> Path:
    db = tmp_path / "kanban.db"
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE tasks (
            id TEXT PRIMARY KEY, title TEXT, body TEXT, assignee TEXT, status TEXT,
            priority INTEGER DEFAULT 0, created_at INTEGER DEFAULT 100, completed_at INTEGER,
            result TEXT, current_run_id INTEGER
        );
        CREATE TABLE task_comments (
            id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, author TEXT, body TEXT,
            created_at INTEGER DEFAULT 100
        );
        CREATE TABLE task_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, run_id INTEGER,
            kind TEXT, payload TEXT, created_at INTEGER DEFAULT 100
        );
        """
    )
    conn.commit()
    return db


def add_task(
    db: Path,
    task_id: str,
    title: str = "Card",
    *,
    status: str = "todo",
    assignee: str = "alfred",
    body: str = "Do the thing",
    result: str = "",
) -> None:
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT OR REPLACE INTO tasks (id, title, body, assignee, status, result) VALUES (?,?,?,?,?,?)",
        (task_id, title, body, assignee, status, result),
    )
    conn.commit()
    conn.close()


def set_status(
    db: Path, task_id: str, status: str, *, result: str | None = None
) -> None:
    conn = sqlite3.connect(db)
    if result is not None:
        conn.execute(
            "UPDATE tasks SET status = ?, result = ? WHERE id = ?",
            (status, result, task_id),
        )
    else:
        conn.execute("UPDATE tasks SET status = ? WHERE id = ?", (status, task_id))
    conn.commit()
    conn.close()


def add_comment(db: Path, task_id: str, author: str, body: str) -> None:
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO task_comments (task_id, author, body) VALUES (?,?,?)",
        (task_id, author, body),
    )
    conn.commit()
    conn.close()


def add_event(db: Path, task_id: str, kind: str, payload: dict) -> None:
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO task_events (task_id, kind, payload) VALUES (?,?,?)",
        (task_id, kind, json.dumps(payload)),
    )
    conn.commit()
    conn.close()


def make_cfg(tmp_path: Path, **overrides) -> dict:
    cfg = {
        "enabled": True,
        "workspace": "Agents",
        "project_name": "Kanban",
        "project_id": "",
        "section_todo": "To do",
        "section_in_progress": "In progress",
        "section_done": "Done",
        "assignee_map": {
            "default": "Jarvis",
            "alfred": "Alfred",
            "scout": "Scout",
            "scribe": "Scribe",
            "tutor": "Tutor",
        },
        "board": "default",
        "state_file": str(tmp_path / "state.json"),
        "log_file": str(tmp_path / "sync.log"),
        "budget_seconds": 10.0,
        "request_timeout": 3.0,
        "max_tasks_per_tick": 25,
        "complete_on_done": False,
        "reverse_sync": True,
        "retry_backoff_seconds": 0,
    }
    cfg.update(overrides)
    return cfg


def run_sync(
    tmp_path: Path,
    mcp: FakeMcp,
    db: Path,
    *,
    token: str | None = TOKEN,
    cfg_overrides: dict | None = None,
    task_id: str | None = None,
    complete_card=None,
) -> dict:
    cfg = make_cfg(tmp_path, **(cfg_overrides or {}))
    engine = sync.SyncEngine(
        cfg,
        client=mcp,
        db_path=db,
        state_path=tmp_path / "state.json",
        token=TOKEN if token is None else token,
        complete_card=complete_card,
    )
    return engine.reconcile(board="default", task_id=task_id)


class FakeCompleter:
    """Stub for the Hermes kanban complete call; flips the temp DB row like the real API."""

    def __init__(self, db: Path, *, allow: bool = True):
        self.db = db
        self.allow = allow
        self.calls: list[dict] = []

    def __call__(self, board: str, task_id: str, result_text: str, metadata: dict):
        self.calls.append(
            {
                "board": board,
                "task_id": task_id,
                "result": result_text,
                "metadata": metadata,
            }
        )
        if not self.allow:
            return False, "refused by kanban API"
        conn = sqlite3.connect(self.db)
        conn.execute(
            "UPDATE tasks SET status = 'done', result = ? WHERE id = ? AND status != 'done'",
            (result_text, task_id),
        )
        conn.commit()
        conn.close()
        return True, "completed"


def task_status(db: Path, task_id: str) -> str:
    conn = sqlite3.connect(db)
    row = conn.execute("SELECT status FROM tasks WHERE id = ?", (task_id,)).fetchone()
    conn.close()
    return row[0] if row else ""


def task_result(db: Path, task_id: str) -> str:
    conn = sqlite3.connect(db)
    row = conn.execute("SELECT result FROM tasks WHERE id = ?", (task_id,)).fetchone()
    conn.close()
    return row[0] if row and row[0] else ""


def load_state(tmp_path: Path) -> dict:
    return json.loads((tmp_path / "state.json").read_text("utf-8"))


# --------------------------------------------------------------------------


def test_create_new_card(tmp_path):
    db = make_db(tmp_path)
    add_task(
        db, "t_abc", "Fix the widget", assignee="alfred", body="Body text " + "x" * 1000
    )
    mcp = FakeMcp()
    summary = run_sync(tmp_path, mcp, db)
    assert summary["created"] == 1
    creates = mcp.tool_calls("create_tasks")
    assert len(creates) == 1
    item = creates[0]["items"][0]
    assert item["project_id"] == PROJECT_ID
    assert item["section_id"] == TODO_ID
    assert item["title"] == "Fix the widget"
    assert item["assignee"] == "Alfred"
    assert "Hermes card t_abc" in item["description"]
    assert len(item["description"]) < 1100
    assert creates[0]["client_request_id"] == "hermes-kanban-default-t_abc"
    state = load_state(tmp_path)
    entry = state["tasks"]["default:t_abc"]
    assert entry["ot_id"] == "ot-1"
    assert entry["last_status"] == "todo"
    assert entry["pending"] is False


def test_idempotent_resync_no_duplicate(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc")
    mcp = FakeMcp()
    run_sync(tmp_path, mcp, db)
    summary = run_sync(tmp_path, mcp, db)
    assert len(mcp.tool_calls("create_tasks")) == 1
    assert summary["created"] == 0
    assert len(mcp.tasks) == 1
    # state loss: adoption by title + deterministic client_request_id still prevent duplicates
    (tmp_path / "state.json").unlink()
    mcp2_calls_before = len(mcp.tool_calls("create_tasks"))
    run_sync(tmp_path, mcp, db)
    assert (
        len(mcp.tool_calls("create_tasks")) == mcp2_calls_before
    )  # adopted, not created
    assert len(mcp.tasks) == 1


def test_status_moves_running_then_done(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc", assignee="default")
    mcp = FakeMcp()
    run_sync(tmp_path, mcp, db)
    ot_id = load_state(tmp_path)["tasks"]["default:t_abc"]["ot_id"]
    assert mcp.section_name(ot_id) == "To do"

    set_status(db, "t_abc", "running")
    run_sync(tmp_path, mcp, db)
    assert mcp.section_name(ot_id) == "In progress"
    assert ot_id == load_state(tmp_path)["tasks"]["default:t_abc"]["ot_id"]
    assert "Working: default" in mcp.comments_for(ot_id)

    add_event(db, "t_abc", "completed", {"summary": "Done and dusted"})
    set_status(db, "t_abc", "done", result="Result: all green")
    run_sync(tmp_path, mcp, db)
    assert mcp.section_name(ot_id) == "Done"
    completed_comments = [
        c for c in mcp.comments_for(ot_id) if c.startswith("Completed:")
    ]
    assert completed_comments == ["Completed: Result: all green"]
    # complete_on_done defaults to False -> task stays open in the Done column
    assert mcp.tool_calls("complete_tasks") == []
    assert mcp.tasks[ot_id]["completed"] is False


def test_complete_on_done_flag_calls_complete_tasks(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc", status="done", result="finished")
    mcp = FakeMcp()
    run_sync(tmp_path, mcp, db, cfg_overrides={"complete_on_done": True})
    ot_id = load_state(tmp_path)["tasks"]["default:t_abc"]["ot_id"]
    assert mcp.tasks[ot_id]["completed"] is True
    assert len(mcp.tool_calls("complete_tasks")) == 1
    # second pass does not complete again
    run_sync(tmp_path, mcp, db, cfg_overrides={"complete_on_done": True})
    assert len(mcp.tool_calls("complete_tasks")) == 1


def test_comment_dedupe_and_mirror(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc")
    mcp = FakeMcp()
    run_sync(tmp_path, mcp, db)
    ot_id = load_state(tmp_path)["tasks"]["default:t_abc"]["ot_id"]
    add_comment(db, "t_abc", "alfred", "Progress: half way")
    run_sync(tmp_path, mcp, db)
    run_sync(tmp_path, mcp, db)
    mirrored = [c for c in mcp.comments_for(ot_id) if c.startswith("**alfred**")]
    assert mirrored == ["**alfred**: Progress: half way"]
    # duplicate deterministic comment id is treated as already mirrored, not an error
    add_comment(db, "t_abc", "alfred", "Second note")
    run_sync(tmp_path, mcp, db)
    run_sync(tmp_path, mcp, db)
    mirrored = [c for c in mcp.comments_for(ot_id) if c.startswith("**alfred**")]
    assert mirrored == ["**alfred**: Progress: half way", "**alfred**: Second note"]
    assert load_state(tmp_path)["tasks"]["default:t_abc"]["pending"] is False


def test_blocked_comment_once_per_distinct_reason(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc")
    mcp = FakeMcp()
    run_sync(tmp_path, mcp, db)
    ot_id = load_state(tmp_path)["tasks"]["default:t_abc"]["ot_id"]
    add_event(db, "t_abc", "blocked", {"reason": "needs credentials"})
    set_status(db, "t_abc", "blocked")
    run_sync(tmp_path, mcp, db)
    run_sync(tmp_path, mcp, db)
    blocked = [c for c in mcp.comments_for(ot_id) if c.startswith("Blocked:")]
    assert blocked == ["Blocked: needs credentials"]
    assert mcp.section_name(ot_id) == "In progress"
    # a different reason posts once more
    add_event(db, "t_abc", "blocked", {"reason": "waiting on human input"})
    run_sync(tmp_path, mcp, db)
    run_sync(tmp_path, mcp, db)
    blocked = [c for c in mcp.comments_for(ot_id) if c.startswith("Blocked:")]
    assert blocked == ["Blocked: needs credentials", "Blocked: waiting on human input"]


def test_missing_token_is_noop(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc")
    mcp = FakeMcp()
    summary = run_sync(tmp_path, mcp, db, token="")
    assert mcp.calls == []
    assert summary["created"] == 0
    log = (tmp_path / "sync.log").read_text("utf-8")
    assert "missing" in log
    assert (
        not (tmp_path / "state.json").exists()
        or "default:t_abc" not in load_state(tmp_path)["tasks"]
    )


def test_mcp_error_keeps_pending_and_retries(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc")
    mcp = FakeMcp()
    mcp.fail_tools["create_tasks"] = sync.McpError("HTTP 503", code=503)
    summary = run_sync(tmp_path, mcp, db)
    assert summary["created"] == 0
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert entry["pending"] is True
    assert entry["ot_id"] is None
    # recovery on next tick
    summary = run_sync(tmp_path, mcp, db)
    assert summary["created"] == 1
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert entry["pending"] is False
    assert entry["ot_id"] == "ot-1"


def test_comment_failure_retries_without_duplicate_task(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc")
    mcp = FakeMcp()
    run_sync(tmp_path, mcp, db)
    ot_id = load_state(tmp_path)["tasks"]["default:t_abc"]["ot_id"]
    add_comment(db, "t_abc", "alfred", "note that fails once")
    mcp.fail_tools["add_comment"] = sync.McpError("HTTP 502", code=502)
    run_sync(tmp_path, mcp, db)
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert entry["pending"] is True
    assert entry["last_comment_id"] == 0
    run_sync(tmp_path, mcp, db)
    assert len(mcp.tool_calls("create_tasks")) == 1
    assert mcp.comments_for(ot_id) == ["**alfred**: note that fails once"]
    assert load_state(tmp_path)["tasks"]["default:t_abc"]["pending"] is False


def test_unmapped_profile(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc", assignee="donna")
    mcp = FakeMcp()
    run_sync(tmp_path, mcp, db)
    item = mcp.tool_calls("create_tasks")[0]["items"][0]
    assert "assignee" not in item
    ot_id = load_state(tmp_path)["tasks"]["default:t_abc"]["ot_id"]
    unmapped = [c for c in mcp.comments_for(ot_id) if c.startswith("Profile: donna")]
    assert len(unmapped) == 1
    assert "unassigned" in unmapped[0]
    run_sync(tmp_path, mcp, db)
    assert (
        len([c for c in mcp.comments_for(ot_id) if c.startswith("Profile: donna")]) == 1
    )


def test_auth_error_is_warned_and_noop(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc")
    mcp = FakeMcp()
    mcp.fail_tools["list_projects"] = sync.McpError("HTTP 401", code=401, auth=True)
    summary = run_sync(tmp_path, mcp, db)
    assert summary["created"] == 0
    assert "default:t_abc" not in (load_state(tmp_path).get("tasks") or {})
    log = (tmp_path / "sync.log").read_text("utf-8")
    assert "401" in log


def test_archived_card_skipped(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc", status="archived")
    mcp = FakeMcp()
    summary = run_sync(tmp_path, mcp, db)
    assert mcp.tool_calls("create_tasks") == []
    assert summary["created"] == 0


def test_secrets_redacted_from_description(tmp_path):
    db = make_db(tmp_path)
    add_task(
        db,
        "t_abc",
        body="api_key=supersecretvalue123 use token: abcdefghijklmnop1234567890",
    )
    mcp = FakeMcp()
    run_sync(tmp_path, mcp, db)
    desc = mcp.tool_calls("create_tasks")[0]["items"][0]["description"]
    assert "supersecretvalue123" not in desc
    assert "abcdefghijklmnop1234567890" not in desc
    assert "Hermes card t_abc" in desc


# --------------------------------------------------------------------------
# reverse sync: OpenTodo-side completion -> Hermes card complete


def test_ot_completion_completes_hermes_card_once(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc", "Card to finish", status="ready", assignee="alfred")
    mcp = FakeMcp()
    completer = FakeCompleter(db)
    run_sync(tmp_path, mcp, db, complete_card=completer)
    ot_id = load_state(tmp_path)["tasks"]["default:t_abc"]["ot_id"]
    # Mohamed ticks the mirrored task completed in OpenTodo
    mcp.tasks[ot_id]["completed"] = True
    mcp.tasks[ot_id]["completed_at"] = "2026-12-21T13:05:00Z"

    summary = run_sync(tmp_path, mcp, db, complete_card=completer)
    assert summary["reverse_completed"] == 1
    assert len(completer.calls) == 1
    call = completer.calls[0]
    assert call["task_id"] == "t_abc"
    assert call["result"].startswith("Completed in OpenTodo by Mohamed (mirrored task ")
    assert ot_id in call["result"]
    assert call["metadata"]["opentodo_task_id"] == ot_id
    assert call["metadata"]["reverse_sync"] is True
    assert task_status(db, "t_abc") == "done"
    assert ot_id in task_result(db, "t_abc")
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert entry["rev_done_reason"] == "reverse_completed"
    assert entry["completed"] is True
    assert entry["last_status"] == "done"
    assert entry["pending"] is False

    # second and third tick: one-shot, no duplicate completion / comment / OT write
    completes_before = len(mcp.tool_calls("complete_tasks"))
    comments_before = len(mcp.comments)
    run_sync(tmp_path, mcp, db, complete_card=completer)
    run_sync(tmp_path, mcp, db, complete_card=completer)
    assert len(completer.calls) == 1
    assert len(mcp.tool_calls("complete_tasks")) == completes_before
    assert len(mcp.comments) == comments_before


def test_plugin_driven_completion_not_reprocessed(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc", status="running")
    mcp = FakeMcp()
    completer = FakeCompleter(db)
    run_sync(
        tmp_path,
        mcp,
        db,
        cfg_overrides={"complete_on_done": True},
        complete_card=completer,
    )
    ot_id = load_state(tmp_path)["tasks"]["default:t_abc"]["ot_id"]
    # Hermes completes the card -> plugin ticks OT done
    set_status(db, "t_abc", "done", result="worker finished")
    run_sync(
        tmp_path,
        mcp,
        db,
        cfg_overrides={"complete_on_done": True},
        complete_card=completer,
    )
    assert mcp.tasks[ot_id]["completed"] is True
    assert len(mcp.tool_calls("complete_tasks")) == 1
    # the OT completion was plugin-driven: reverse sync must not touch the card
    assert completer.calls == []
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert entry["rev_done_reason"] == "hermes_done"
    run_sync(
        tmp_path,
        mcp,
        db,
        cfg_overrides={"complete_on_done": True},
        complete_card=completer,
    )
    assert completer.calls == []
    assert len(mcp.tool_calls("complete_tasks")) == 1
    assert task_result(db, "t_abc") == "worker finished"


def test_running_card_protected_then_completed_after_release(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc", status="running")
    mcp = FakeMcp()
    completer = FakeCompleter(db)
    run_sync(tmp_path, mcp, db, complete_card=completer)
    ot_id = load_state(tmp_path)["tasks"]["default:t_abc"]["ot_id"]
    mcp.tasks[ot_id]["completed"] = True
    mcp.tasks[ot_id]["completed_at"] = "2026-12-21T13:05:00Z"

    # card is under a live worker claim: never yank it
    summary = run_sync(tmp_path, mcp, db, complete_card=completer)
    assert summary["reverse_completed"] == 0
    assert summary["reverse_pending"] >= 1
    assert completer.calls == []
    assert task_status(db, "t_abc") == "running"
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert entry["reverse_pending"] is True
    assert "running" in entry["reverse_pending_error"]
    assert "rev_done" not in entry
    # still running on the next tick: still deferred, no completion call
    run_sync(tmp_path, mcp, db, complete_card=completer)
    assert completer.calls == []

    # worker claim released (card blocked) -> next tick completes it
    set_status(db, "t_abc", "blocked")
    summary = run_sync(tmp_path, mcp, db, complete_card=completer)
    assert summary["reverse_completed"] == 1
    assert len(completer.calls) == 1
    assert task_status(db, "t_abc") == "done"
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert entry["reverse_pending"] is False
    assert entry["rev_done_reason"] == "reverse_completed"


def test_running_card_finished_by_worker_is_noop(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc", status="running")
    mcp = FakeMcp()
    completer = FakeCompleter(db)
    run_sync(tmp_path, mcp, db, complete_card=completer)
    ot_id = load_state(tmp_path)["tasks"]["default:t_abc"]["ot_id"]
    mcp.tasks[ot_id]["completed"] = True
    run_sync(tmp_path, mcp, db, complete_card=completer)
    # worker finishes the card itself before the OT tick matters
    set_status(db, "t_abc", "done", result="worker done")
    summary = run_sync(tmp_path, mcp, db, complete_card=completer)
    assert summary["reverse_completed"] == 0
    assert completer.calls == []
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert entry["rev_done_reason"] == "hermes_done"
    assert entry["reverse_pending"] is False
    assert task_result(db, "t_abc") == "worker done"


def test_already_done_card_is_noop(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc", status="running")
    mcp = FakeMcp()
    completer = FakeCompleter(db)
    run_sync(tmp_path, mcp, db, complete_card=completer)
    ot_id = load_state(tmp_path)["tasks"]["default:t_abc"]["ot_id"]
    # Hermes card closed by normal flow; OT task later completed by hand
    set_status(db, "t_abc", "done", result="done by worker")
    mcp.tasks[ot_id]["completed"] = True
    summary = run_sync(tmp_path, mcp, db, complete_card=completer)
    assert summary["reverse_completed"] == 0
    assert summary["reverse_noop"] == 1
    assert completer.calls == []
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert entry["rev_done_reason"] == "hermes_done"
    assert task_result(db, "t_abc") == "done by worker"


def test_reverse_refusal_retries_then_completes(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc", status="ready")
    mcp = FakeMcp()
    completer = FakeCompleter(db, allow=False)
    run_sync(tmp_path, mcp, db, complete_card=completer)
    ot_id = load_state(tmp_path)["tasks"]["default:t_abc"]["ot_id"]
    mcp.tasks[ot_id]["completed"] = True

    summary = run_sync(tmp_path, mcp, db, complete_card=completer)
    assert summary["reverse_completed"] == 0
    assert summary["reverse_pending"] == 1
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert entry["reverse_pending"] is True
    assert "refused" in entry["reverse_pending_error"]
    assert "rev_done" not in entry
    assert task_status(db, "t_abc") == "ready"

    completer.allow = True
    summary = run_sync(tmp_path, mcp, db, complete_card=completer)
    assert summary["reverse_completed"] == 1
    assert task_status(db, "t_abc") == "done"
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert entry["rev_done_reason"] == "reverse_completed"
    assert entry["reverse_pending"] is False
    assert "reverse_pending_error" not in entry


def test_reverse_sync_disabled_by_config(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc", status="ready")
    mcp = FakeMcp()
    completer = FakeCompleter(db)
    run_sync(
        tmp_path,
        mcp,
        db,
        cfg_overrides={"reverse_sync": False},
        complete_card=completer,
    )
    ot_id = load_state(tmp_path)["tasks"]["default:t_abc"]["ot_id"]
    mcp.tasks[ot_id]["completed"] = True
    summary = run_sync(
        tmp_path,
        mcp,
        db,
        cfg_overrides={"reverse_sync": False},
        complete_card=completer,
    )
    assert summary["reverse_completed"] == 0
    assert completer.calls == []
    assert task_status(db, "t_abc") == "ready"
    assert "rev_done" not in load_state(tmp_path)["tasks"]["default:t_abc"]


def test_reverse_state_persists_across_engines(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc", status="ready")
    mcp = FakeMcp()
    completer = FakeCompleter(db)
    run_sync(tmp_path, mcp, db, complete_card=completer)
    ot_id = load_state(tmp_path)["tasks"]["default:t_abc"]["ot_id"]
    mcp.tasks[ot_id]["completed"] = True
    mcp.tasks[ot_id]["completed_at"] = "2026-12-21T13:05:00Z"
    run_sync(tmp_path, mcp, db, complete_card=completer)
    assert len(completer.calls) == 1
    # state persisted on disk with the one-shot markers
    stored = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert stored["rev_done_reason"] == "reverse_completed"
    assert stored["rev_result"].startswith("Completed in OpenTodo by Mohamed")
    assert stored["completed"] is True
    # a brand-new engine (simulated restart) reading the persisted state is idempotent
    fresh = FakeCompleter(db)
    run_sync(tmp_path, mcp, db, complete_card=fresh)
    assert fresh.calls == []


# --------------------------------------------------------------------------
# deleted OpenTodo task: mark gone once, stop retrying, never recreate blindly


def test_absent_error_classification():
    task_absent = sync.McpError(
        "no such task (unknown, deleted, or not visible to you); nothing was changed",
        code="not_found",
        payload={"error": "not_found"},
    )
    assert sync.is_absent_error(task_absent) is True
    with_ids = sync.McpError(
        "no such task (unknown, deleted, or not visible to you); nothing was changed",
        code="not_found",
        payload={"error": "not_found", "ids": ["ot-1"]},
    )
    assert sync.is_absent_error(with_ids, "ot-1") is True
    assert sync.is_absent_error(with_ids, "ot-2") is False
    assert (
        sync.is_absent_error(
            sync.McpError(
                "task deleted", code="task_deleted", payload={"error": "task_deleted"}
            ),
            "ot-1",
        )
        is True
    )
    neutral_ids = sync.McpError(
        "not found", code="not_found", payload={"error": "not_found", "ids": ["ot-1"]}
    )
    assert sync.is_absent_error(neutral_ids, "ot-1") is True
    assert sync.is_absent_error(neutral_ids) is True
    assert sync.is_absent_error(neutral_ids, "ot-2") is False
    for scoped in (
        "section To do not found",
        "project Kanban not found",
        "assignee Alfred not found",
        "member Alfred not found",
        "comment 42 not found",
        "workspace Agents not found",
    ):
        scoped_exc = sync.McpError(
            scoped,
            code="not_found",
            payload={"error": "not_found", "ids": ["ot-1"]},
        )
        assert sync.is_absent_error(scoped_exc, "ot-1") is False, scoped_exc
        assert sync.is_absent_error(scoped_exc) is False, scoped_exc
    not_absent = [
        sync.McpError(
            "section To do not found", code="not_found", payload={"error": "not_found"}
        ),
        sync.McpError(
            "assignee Alfred not found",
            code="not_found",
            payload={"error": "not_found"},
        ),
        sync.McpError(
            "project Kanban not found", code="not_found", payload={"error": "not_found"}
        ),
        sync.McpError("not found", code="not_found", payload={"error": "not_found"}),
        sync.McpError("HTTP 404", code=404),
        sync.McpError("HTTP 410", code=410),
        sync.McpError("task not found", code="rpc"),
        sync.McpError("not found", code="rpc"),
    ]
    for exc in not_absent:
        assert sync.is_absent_error(exc, "ot-1") is False, exc
    transient = [
        sync.McpError("HTTP 503", code=503),
        sync.McpError("HTTP 429", code=429),
        sync.McpError("rate limit exceeded", code="rpc"),
        sync.McpError("transport error: timed out", code="transport"),
        sync.McpError("sync budget exhausted", code="budget", budget=True),
        sync.McpError("HTTP 401", code=401, auth=True),
        TimeoutError("timed out"),
    ]
    for exc in transient:
        assert sync.is_absent_error(exc) is False, exc


def test_deleted_ot_task_marked_gone_once(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc", status="running")
    mcp = FakeMcp()
    completer = FakeCompleter(db)
    run_sync(
        tmp_path,
        mcp,
        db,
        cfg_overrides={"complete_on_done": True},
        complete_card=completer,
    )
    ot_id = load_state(tmp_path)["tasks"]["default:t_abc"]["ot_id"]
    # Mohamed trashes the mirrored OpenTodo task, then the Hermes card completes
    mcp.delete_task(ot_id)
    set_status(db, "t_abc", "done", result="finished")
    summary = run_sync(
        tmp_path,
        mcp,
        db,
        cfg_overrides={"complete_on_done": True},
        complete_card=completer,
    )
    assert summary["pending"] == 0
    assert summary["errors"] == []
    assert summary["gone"] == 1
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert entry["gone"] is True
    assert entry["pending"] is False
    assert entry["completed"] is True
    assert entry["gone_status"] == "done"
    assert "last_error" not in entry
    # gone was logged once
    log = (tmp_path / "sync.log").read_text("utf-8")
    assert log.count(f"ot task {ot_id} is gone in OpenTodo") == 1

    # further ticks: no more calls against the dead ot_id, no pending, no recreate
    calls_before = len(mcp.calls)
    creates_before = len(mcp.tool_calls("create_tasks"))
    for _ in range(3):
        summary = run_sync(
            tmp_path,
            mcp,
            db,
            cfg_overrides={"complete_on_done": True},
            complete_card=completer,
        )
        assert summary["pending"] == 0
        assert summary["errors"] == []
        assert summary["gone"] == 0
    assert len(mcp.calls) == calls_before
    assert len(mcp.tool_calls("create_tasks")) == creates_before
    assert (tmp_path / "sync.log").read_text("utf-8").count(
        f"ot task {ot_id} is gone"
    ) == 1
    assert completer.calls == []


def test_transient_error_keeps_pending_and_retries(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc", status="todo")
    mcp = FakeMcp()
    run_sync(tmp_path, mcp, db)
    ot_id = load_state(tmp_path)["tasks"]["default:t_abc"]["ot_id"]
    set_status(db, "t_abc", "running")
    # transient failure on the move: must stay pending, NOT be marked gone
    mcp.fail_tools["move_tasks"] = sync.McpError("HTTP 503", code=503)
    summary = run_sync(tmp_path, mcp, db)
    assert summary["pending"] == 1
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert entry["pending"] is True
    assert not entry.get("gone")
    # rate-limit answer short-circuits the tick cleanly with a cooldown (no pending mark)
    mcp.fail_tools["move_tasks"] = sync.McpError("rate limit exceeded", code="rpc")
    summary = run_sync(tmp_path, mcp, db)
    assert summary["rate_limited"] == 1
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert entry["pending"] is True
    assert not entry.get("gone")
    # clear the cooldown so the next tick can retry
    state = load_state(tmp_path)
    state["meta"]["pacer"]["cooldown_until"] = 0
    (tmp_path / "state.json").write_text(json.dumps(state), "utf-8")
    # next tick succeeds: forward sync still works
    summary = run_sync(tmp_path, mcp, db)
    assert summary["pending"] == 0
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert entry["pending"] is False
    assert not entry.get("gone")
    assert mcp.section_name(ot_id) == "In progress"


def test_gone_entry_not_recreated_until_hermes_card_changes(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc", status="todo", title="Card that lost its mirror")
    mcp = FakeMcp()
    run_sync(tmp_path, mcp, db)
    old_ot = load_state(tmp_path)["tasks"]["default:t_abc"]["ot_id"]
    mcp.delete_task(old_ot)
    # the card moves on: the dead ot_id answers not_found -> marked gone
    set_status(db, "t_abc", "running")
    summary = run_sync(tmp_path, mcp, db)
    assert summary["pending"] == 0
    assert summary["gone"] == 1
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert entry["gone"] is True
    assert entry["pending"] is False
    assert entry["gone_status"] == "running"

    # unchanged card: never recreated, never retried
    creates_before = len(mcp.tool_calls("create_tasks"))
    calls_before = len(mcp.calls)
    for _ in range(2):
        summary = run_sync(tmp_path, mcp, db)
        assert summary["pending"] == 0
        assert summary["created"] == 0
    assert len(mcp.tool_calls("create_tasks")) == creates_before
    assert len(mcp.calls) == calls_before

    # the Hermes card itself changes (new comment) -> mirror is rebuilt fresh
    add_comment(db, "t_abc", "alfred", "Still working on it")
    summary = run_sync(tmp_path, mcp, db)
    assert summary["created"] == 1
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    new_ot = entry["ot_id"]
    assert new_ot and new_ot != old_ot
    assert not entry.get("gone")
    assert entry["pending"] is False
    assert entry["recreated"] == 1
    assert (
        mcp.tool_calls("create_tasks")[-1]["client_request_id"]
        == "hermes-kanban-default-t_abc-r1"
    )
    assert mcp.section_name(new_ot) == "In progress"
    assert "**alfred**: Still working on it" in mcp.comments_for(new_ot)


# --------------------------------------------------------------------------
# task-scoped absence classification (engine level)


def test_non_task_not_found_keeps_pending_not_gone(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc", status="todo")
    mcp = FakeMcp()
    run_sync(tmp_path, mcp, db)
    ot_id = load_state(tmp_path)["tasks"]["default:t_abc"]["ot_id"]
    set_status(db, "t_abc", "running")
    mcp.fail_tools["move_tasks"] = sync.McpError(
        "section not found", code="not_found", payload={"error": "not_found"}
    )
    summary = run_sync(tmp_path, mcp, db)
    assert summary["gone"] == 0
    assert summary["pending"] == 1
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert entry["pending"] is True
    assert not entry.get("gone")
    assert "not found" in entry["last_error"].lower()

    mcp.fail_tools["move_tasks"] = sync.McpError(
        "assignee not found", code="not_found", payload={"error": "not_found"}
    )
    summary = run_sync(tmp_path, mcp, db)
    assert summary["gone"] == 0
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert entry["pending"] is True
    assert not entry.get("gone")

    mcp.delete_task(ot_id)
    summary = run_sync(tmp_path, mcp, db)
    assert summary["gone"] == 1
    assert summary["pending"] == 0
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert entry["gone"] is True
    assert entry["pending"] is False
    summary = run_sync(tmp_path, mcp, db)
    assert summary["gone"] == 0


def test_stale_section_cache_refreshes_and_retries_move(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc", status="todo")
    mcp = FakeMcp()
    run_sync(tmp_path, mcp, db)
    ot_id = load_state(tmp_path)["tasks"]["default:t_abc"]["ot_id"]
    assert len(mcp.tool_calls("list_projects")) == 1
    mcp.section_ids["In progress"] = "new-in-progress-id"
    set_status(db, "t_abc", "running")
    mcp.fail_tools["move_tasks"] = sync.McpError(
        "section not found", code="not_found", payload={"error": "not_found"}
    )
    summary = run_sync(tmp_path, mcp, db)
    assert summary["gone"] == 0
    assert summary["moved"] == 1
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert not entry.get("gone")
    assert entry["section"] == "In progress"
    assert entry["pending"] is False
    assert mcp.tasks[ot_id]["section_id"] == "new-in-progress-id"
    assert mcp.section_name(ot_id) == "In progress"
    state = load_state(tmp_path)
    assert state["project"]["sections"]["In progress"] == "new-in-progress-id"
    assert len(mcp.tool_calls("list_projects")) == 2


def test_project_cache_ttl_forces_resolve(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc")
    mcp = FakeMcp()
    run_sync(tmp_path, mcp, db)
    assert len(mcp.tool_calls("list_projects")) == 1
    run_sync(tmp_path, mcp, db)
    assert len(mcp.tool_calls("list_projects")) == 1
    state = load_state(tmp_path)
    state["project"]["resolved_at"] = 0
    (tmp_path / "state.json").write_text(json.dumps(state), "utf-8")
    run_sync(tmp_path, mcp, db)
    assert len(mcp.tool_calls("list_projects")) == 2
    assert load_state(tmp_path)["project"]["resolved_at"] > 0


# --------------------------------------------------------------------------
# rate limit, pacing, daily limit, backoff


def test_rate_limit_429_sets_cooldown_and_skips_ticks(tmp_path, monkeypatch):
    db = make_db(tmp_path)
    add_task(db, "t_abc")
    mcp = FakeMcp()
    clock = [1_800_000_000.0]
    monkeypatch.setattr(sync.time, "time", lambda: clock[0])
    mcp.fail_tools["create_tasks"] = sync.McpError(
        "HTTP 429", code=429, retry_after=120
    )
    summary = run_sync(tmp_path, mcp, db)
    assert summary["rate_limited"] == 1
    assert summary["pending"] == 0
    state = load_state(tmp_path)
    assert state["meta"]["pacer"]["cooldown_until"] == clock[0] + 120
    log = (tmp_path / "sync.log").read_text("utf-8")
    assert "rate_limited retry_after=120" in log
    entry = state["tasks"]["default:t_abc"]
    assert entry["pending"] is False
    assert "last_error" not in entry

    calls_after = len(mcp.calls)
    log_len = len(log)
    summary2 = run_sync(tmp_path, mcp, db)
    assert len(mcp.calls) == calls_after
    assert len((tmp_path / "sync.log").read_text("utf-8")) == log_len
    assert summary2["rate_limited"] == 0
    assert summary2["created"] == 0

    clock[0] += 121
    summary3 = run_sync(tmp_path, mcp, db)
    assert summary3["created"] == 1
    assert load_state(tmp_path)["tasks"]["default:t_abc"]["ot_id"]


def test_pacing_stops_after_write_tokens_refill(tmp_path, monkeypatch):
    db = make_db(tmp_path)
    add_task(db, "t1", "One")
    add_task(db, "t2", "Two")
    add_task(db, "t3", "Three")
    mcp = FakeMcp()
    clock = [1_800_000_000.0]
    monkeypatch.setattr(sync.time, "time", lambda: clock[0])
    summary = run_sync(tmp_path, mcp, db)
    assert summary["created"] == 3
    for tid in ("t1", "t2", "t3"):
        add_comment(db, tid, "alfred", f"note {tid}")
    overrides = {"write_calls_per_minute": 2}
    summary = run_sync(tmp_path, mcp, db, cfg_overrides=overrides)
    assert summary["paced"] == 1
    assert summary["commented"] == 2
    assert len(mcp.comments) == 2
    state = load_state(tmp_path)
    assert state["meta"]["pacer"]["tokens"] == 0.0
    for tid in ("t1", "t2", "t3"):
        entry = state["tasks"][f"default:{tid}"]
        assert entry["pending"] is False
        assert "last_error" not in entry

    clock[0] += 31
    summary = run_sync(tmp_path, mcp, db, cfg_overrides=overrides)
    assert summary["paced"] == 0
    assert summary["commented"] == 1
    assert len(mcp.comments) == 3


def test_daily_item_limit_stops_writes(tmp_path, monkeypatch):
    db = make_db(tmp_path)
    add_task(db, "t1", "One")
    add_task(db, "t2", "Two")
    add_task(db, "t3", "Three")
    mcp = FakeMcp()
    clock = [1_800_000_000.0]
    monkeypatch.setattr(sync.time, "time", lambda: clock[0])
    run_sync(tmp_path, mcp, db)
    for tid in ("t1", "t2", "t3"):
        add_comment(db, tid, "alfred", f"note {tid}")
    state = load_state(tmp_path)
    state["meta"]["pacer"]["day_items"] = 0
    (tmp_path / "state.json").write_text(json.dumps(state), "utf-8")
    summary = run_sync(tmp_path, mcp, db, cfg_overrides={"daily_item_limit": 2})
    assert summary["paced"] == 1
    assert summary["commented"] == 2
    assert len(mcp.comments) == 2
    state = load_state(tmp_path)
    assert state["meta"]["pacer"]["day_items"] == 2
    for tid in ("t1", "t2", "t3"):
        entry = state["tasks"][f"default:{tid}"]
        assert entry["pending"] is False
        assert "last_error" not in entry


def test_backoff_orders_due_cards_caps_and_clears(tmp_path, monkeypatch):
    db = make_db(tmp_path)
    add_task(db, "a", "Card A", status="todo")
    add_task(db, "b", "Card B", status="todo")
    conn = sqlite3.connect(db)
    conn.execute("UPDATE tasks SET created_at = 100 WHERE id = 'a'")
    conn.execute("UPDATE tasks SET created_at = 200 WHERE id = 'b'")
    conn.commit()
    conn.close()
    mcp = FakeMcp()
    clock = [1_800_000_000.0]
    monkeypatch.setattr(sync.time, "time", lambda: clock[0])
    run_sync(tmp_path, mcp, db)
    ot_a = load_state(tmp_path)["tasks"]["default:a"]["ot_id"]
    ot_b = load_state(tmp_path)["tasks"]["default:b"]["ot_id"]
    add_comment(db, "a", "alfred", "A note")
    add_comment(db, "b", "alfred", "B note")
    overrides = {
        "retry_backoff_seconds": 15,
        "retry_backoff_max_seconds": 900,
        "max_tasks_per_tick": 1,
    }
    mcp.fail_tools["add_comment"] = sync.McpError("HTTP 503", code=503)
    summary = run_sync(tmp_path, mcp, db, cfg_overrides=overrides)
    assert summary["pending"] == 1
    entry_a = load_state(tmp_path)["tasks"]["default:a"]
    assert entry_a["attempts"] == 1
    assert entry_a["next_retry_at"] == clock[0] + 15
    assert entry_a["last_error"]
    assert load_state(tmp_path)["tasks"]["default:b"]["pending"] is False

    # A is excluded during backoff, so newer B syncs (and is not starved)
    summary = run_sync(tmp_path, mcp, db, cfg_overrides=overrides)
    assert summary["commented"] == 1
    assert load_state(tmp_path)["tasks"]["default:a"]["attempts"] == 1
    assert "**alfred**: B note" in mcp.comments_for(ot_b)
    assert not any("A note" in body for body in mcp.comments_for(ot_a))

    # repeated failures grow exponentially and cap at retry_backoff_max_seconds
    for attempt in range(2, 8):
        state = load_state(tmp_path)
        state["tasks"]["default:a"]["next_retry_at"] = 0
        (tmp_path / "state.json").write_text(json.dumps(state), "utf-8")
        mcp.fail_tools["add_comment"] = sync.McpError("HTTP 503", code=503)
        run_sync(tmp_path, mcp, db, cfg_overrides=overrides)
        entry_a = load_state(tmp_path)["tasks"]["default:a"]
        assert entry_a["attempts"] == attempt
        expected = min(900, 15 * (2 ** (attempt - 1)))
        assert entry_a["next_retry_at"] == clock[0] + expected

    # success clears attempts, next_retry_at and last_error
    state = load_state(tmp_path)
    state["tasks"]["default:a"]["next_retry_at"] = 0
    (tmp_path / "state.json").write_text(json.dumps(state), "utf-8")
    summary = run_sync(tmp_path, mcp, db, cfg_overrides=overrides)
    assert summary["pending"] == 0
    entry_a = load_state(tmp_path)["tasks"]["default:a"]
    assert entry_a["pending"] is False
    assert "attempts" not in entry_a
    assert "next_retry_at" not in entry_a
    assert "last_error" not in entry_a
    assert "**alfred**: A note" in mcp.comments_for(ot_a)


# --------------------------------------------------------------------------
# batching


def test_batch_create_three_cards_one_call(tmp_path):
    db = make_db(tmp_path)
    for tid in ("t1", "t2", "t3"):
        add_task(db, tid, f"Title {tid}")
    mcp = FakeMcp()
    summary = run_sync(tmp_path, mcp, db)
    creates = mcp.tool_calls("create_tasks")
    assert len(creates) == 1
    assert len(creates[0]["items"]) == 3
    assert creates[0]["client_request_id"].startswith("hermes-kanban-default-batch-")
    assert len(creates[0]["client_request_id"]) <= 100
    assert summary["created"] == 3
    state = load_state(tmp_path)
    ot_ids = {state["tasks"][f"default:{tid}"]["ot_id"] for tid in ("t1", "t2", "t3")}
    assert len(ot_ids) == 3
    assert len(mcp.tasks) == 3


def test_batch_create_per_item_failure_preserves_others(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_one", "One")
    add_task(db, "t_two", "Two")
    add_task(db, "t_three", "Three")
    mcp = FakeMcp()
    mcp.fail_create_titles.add("Two")
    summary = run_sync(tmp_path, mcp, db)
    creates = mcp.tool_calls("create_tasks")
    assert len(creates) == 1
    assert len(creates[0]["items"]) == 3
    assert summary["created"] == 2
    assert summary["pending"] == 1
    assert len(mcp.tasks) == 2
    state = load_state(tmp_path)
    assert state["tasks"]["default:t_one"]["ot_id"]
    assert state["tasks"]["default:t_one"]["pending"] is False
    assert state["tasks"]["default:t_three"]["ot_id"]
    assert state["tasks"]["default:t_three"]["pending"] is False
    failed = state["tasks"]["default:t_two"]
    assert failed["ot_id"] is None
    assert failed["pending"] is True
    assert failed["attempts"] == 1
    assert "create_tasks item failed" in failed["last_error"]

    mcp.fail_create_titles.clear()
    summary = run_sync(tmp_path, mcp, db)
    assert summary["created"] == 1
    assert len(mcp.tasks) == 3
    assert len(mcp.tool_calls("create_tasks")) == 2
    state = load_state(tmp_path)
    assert state["tasks"]["default:t_two"]["ot_id"]
    assert state["tasks"]["default:t_two"]["pending"] is False


def test_batch_move_same_section_one_call(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t1", "One")
    add_task(db, "t2", "Two")
    mcp = FakeMcp()
    run_sync(tmp_path, mcp, db)
    state = load_state(tmp_path)
    ot1 = state["tasks"]["default:t1"]["ot_id"]
    ot2 = state["tasks"]["default:t2"]["ot_id"]
    set_status(db, "t1", "running")
    set_status(db, "t2", "running")
    summary = run_sync(tmp_path, mcp, db)
    moves = mcp.tool_calls("move_tasks")
    assert len(moves) == 1
    assert set(moves[0]["ids"]) == {ot1, ot2}
    assert moves[0]["project_id"] == PROJECT_ID
    assert moves[0]["section_id"] == IN_PROGRESS_ID
    assert summary["moved"] == 2
    state = load_state(tmp_path)
    assert state["tasks"]["default:t1"]["section"] == "In progress"
    assert state["tasks"]["default:t2"]["section"] == "In progress"


def test_batch_move_per_item_error_keeps_only_that_card_pending(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t1", "One")
    add_task(db, "t2", "Two")
    mcp = FakeMcp()
    run_sync(tmp_path, mcp, db)
    state = load_state(tmp_path)
    ot1 = state["tasks"]["default:t1"]["ot_id"]
    ot2 = state["tasks"]["default:t2"]["ot_id"]
    set_status(db, "t1", "running")
    set_status(db, "t2", "running")
    mcp.fail_move_ids.add(ot1)
    summary = run_sync(tmp_path, mcp, db)
    assert summary["moved"] == 1
    assert summary["pending"] == 1
    state = load_state(tmp_path)
    assert state["tasks"]["default:t1"]["pending"] is True
    assert state["tasks"]["default:t1"]["section"] == "To do"
    assert state["tasks"]["default:t2"]["pending"] is False
    assert state["tasks"]["default:t2"]["section"] == "In progress"
    assert mcp.tasks[ot1]["section_id"] == TODO_ID
    assert mcp.tasks[ot2]["section_id"] == IN_PROGRESS_ID

    mcp.fail_move_ids.clear()
    summary = run_sync(tmp_path, mcp, db)
    assert summary["moved"] == 1
    assert summary["pending"] == 0
    assert load_state(tmp_path)["tasks"]["default:t1"]["section"] == "In progress"


def test_batch_complete_on_done_one_call(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t1", "One", status="done")
    add_task(db, "t2", "Two", status="done")
    mcp = FakeMcp()
    summary = run_sync(tmp_path, mcp, db, cfg_overrides={"complete_on_done": True})
    completes = mcp.tool_calls("complete_tasks")
    assert len(completes) == 1
    assert len(completes[0]["ids"]) == 2
    assert summary["created"] == 2
    assert summary["completed"] == 2
    state = load_state(tmp_path)
    ot_ids = {state["tasks"][f"default:{tid}"]["ot_id"] for tid in ("t1", "t2")}
    assert set(completes[0]["ids"]) == ot_ids
    for ot_id in ot_ids:
        assert mcp.tasks[ot_id]["completed"] is True
    for tid in ("t1", "t2"):
        entry = load_state(tmp_path)["tasks"][f"default:{tid}"]
        assert entry["completed"] is True
        assert entry["pending"] is False


# --------------------------------------------------------------------------
# MCP HTTP error body / Retry-After parsing


def test_rpc_http_error_reads_body_payload_and_retry_after(monkeypatch):
    import io
    import urllib.error

    def fake_urlopen(req, timeout=None):
        body = json.dumps(
            {
                "error": {
                    "code": "task_not_found",
                    "message": "rate limited",
                    "data": {"ids": ["ot-9"]},
                }
            }
        ).encode("utf-8")
        raise urllib.error.HTTPError(
            "https://example.invalid/mcp",
            429,
            "Too Many Requests",
            {"Retry-After": "7"},
            io.BytesIO(body),
        )

    monkeypatch.setattr(sync.urllib.request, "urlopen", fake_urlopen)
    client = sync.McpClient("https://example.invalid/mcp", TOKEN)
    with pytest.raises(sync.McpError) as ei:
        client._rpc("tools/call", {})
    exc = ei.value
    assert exc.code == 429
    assert exc.payload.get("error") == "task_not_found"
    assert exc.payload.get("ids") == ["ot-9"]
    assert exc.retry_after == 7
    assert exc.rate_limited is True

    def fake_plain_urlopen(req, timeout=None):
        raise urllib.error.HTTPError(
            "https://example.invalid/mcp",
            429,
            "Too Many Requests",
            {},
            io.BytesIO(b"try again in 120 seconds"),
        )

    monkeypatch.setattr(sync.urllib.request, "urlopen", fake_plain_urlopen)
    client2 = sync.McpClient("https://example.invalid/mcp", TOKEN)
    with pytest.raises(sync.McpError) as plain:
        client2._rpc("tools/call", {})
    assert plain.value.retry_after == 120
    assert "try again in 120 seconds" in str(plain.value)


# --------------------------------------------------------------------------
# QA coverage additions (task-scoped absence, cache retry, pacing/day/backoff,
# batching <=50, per-item complete failures, config defaults)


def test_absent_error_task_scoped_accepts_and_rejects_matrix():
    for code in ("no_such_task", "task_not_found", "task_deleted"):
        exc = sync.McpError("task not found", code=code, payload={"error": code})
        assert sync.is_absent_error(exc, "ot-1") is True, code
    for msg in (
        "no such task (unknown, deleted, or not visible to you); nothing was changed",
        "task not found",
        "task ot-9 not found",
        "task abc-123 not found",
        "no such task (unknown, deleted)",
    ):
        exc = sync.McpError(msg, code="not_found", payload={"error": "not_found"})
        assert sync.is_absent_error(exc, "ot-9") is True, msg
    # rejected codes win even when the message/payload looks task-absent
    for code in (
        "rpc",
        "transport",
        "create",
        "conflict",
        "parse",
        "empty",
        "budget",
        "pacing",
    ):
        exc = sync.McpError("task not found", code=code, payload={"error": code})
        assert sync.is_absent_error(exc, "ot-1") is False, code
    for exc in (
        sync.McpError(
            "task not found",
            code="not_found",
            payload={"error": "not_found"},
            paced=True,
        ),
        sync.McpError(
            "task not found",
            code="not_found",
            payload={"error": "not_found"},
            rate_limited=True,
        ),
        sync.McpError(
            "task not found",
            code="not_found",
            payload={"error": "rate_limited"},
        ),
        sync.McpError(
            "task not found",
            code="not_found",
            payload={"error": "not_found"},
            budget=True,
        ),
        sync.McpError(
            "task not found",
            code="not_found",
            payload={"error": "not_found"},
            auth=True,
        ),
        sync.McpError("task not found", code=429),
        sync.McpError("task not found", code=500),
        sync.McpError("task not found", code=502),
        sync.McpError("task not found", code=503),
        sync.McpError("task not found", code=504),
    ):
        assert sync.is_absent_error(exc, "ot-1") is False, exc
    for msg in (
        "section To do not found",
        "assignee Alfred not found",
        "project Kanban not found",
        "member Alfred not found",
        "comment 42 not found",
        "workspace Agents not found",
        "label urgent not found",
        "column Done not found",
    ):
        exc = sync.McpError(
            msg, code="not_found", payload={"error": "not_found", "ids": ["ot-1"]}
        )
        assert sync.is_absent_error(exc, "ot-1") is False, msg
    assert (
        sync.is_absent_error(sync.McpError("not found", code="not_found"), "ot-1")
        is False
    )
    assert sync.is_absent_error(sync.McpError("HTTP 404", code=404), "ot-1") is False
    assert sync.is_absent_error(sync.McpError("HTTP 410", code=410), "ot-1") is False


def test_project_resolution_not_found_never_marks_entries_gone(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc")
    mcp = FakeMcp()
    run_sync(tmp_path, mcp, db)
    state = load_state(tmp_path)
    ot_id = state["tasks"]["default:t_abc"]["ot_id"]
    state["project"]["resolved_at"] = 0
    (tmp_path / "state.json").write_text(json.dumps(state), "utf-8")
    mcp.fail_tools["list_projects"] = sync.McpError(
        "project Kanban not found", code="not_found", payload={"error": "not_found"}
    )
    summary = run_sync(tmp_path, mcp, db)
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert summary["gone"] == 0
    assert "project Kanban not found" in summary["errors"][0]
    assert not entry.get("gone")
    assert entry["ot_id"] == ot_id


def test_adoption_not_found_never_marks_entries_gone(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc")
    mcp = FakeMcp()
    mcp.fail_tools["create_tasks"] = sync.McpError("HTTP 503", code=503)
    run_sync(tmp_path, mcp, db)
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert entry["pending"] is True
    assert entry["ot_id"] is None
    mcp.fail_tools["list_tasks"] = sync.McpError(
        "project Kanban not found", code="not_found", payload={"error": "not_found"}
    )
    summary = run_sync(tmp_path, mcp, db)
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert summary["gone"] == 0
    assert not entry.get("gone")
    assert entry["pending"] is True
    assert entry["ot_id"] is None
    assert "adopt list_tasks" in summary["errors"][0]


def test_section_cache_unchanged_id_leaves_pending(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc", status="todo")
    mcp = FakeMcp()
    run_sync(tmp_path, mcp, db)
    assert len(mcp.tool_calls("list_projects")) == 1
    set_status(db, "t_abc", "running")
    mcp.fail_tools["move_tasks"] = sync.McpError(
        "section not found", code="not_found", payload={"error": "not_found"}
    )
    summary = run_sync(tmp_path, mcp, db)
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert summary["gone"] == 0
    assert summary["pending"] == 1
    assert entry["pending"] is True
    assert not entry.get("gone")
    assert entry["section"] == "To do"
    assert "section not found" in entry["last_error"]
    assert len(mcp.tool_calls("list_projects")) == 2


def test_section_cache_refresh_retries_only_once_when_section_still_bad(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc", status="todo")
    mcp = FakeMcp()
    run_sync(tmp_path, mcp, db)
    assert len(mcp.tool_calls("list_projects")) == 1
    mcp.section_ids["In progress"] = "new-in-progress-id"
    set_status(db, "t_abc", "running")
    orig_call_tool = mcp.call_tool
    move_attempts: list[list[str]] = []

    def wrapped(name, arguments):
        if name == "move_tasks":
            move_attempts.append(list(arguments["ids"]))
            raise sync.McpError(
                "section not found", code="not_found", payload={"error": "not_found"}
            )
        return orig_call_tool(name, arguments)

    mcp.call_tool = wrapped
    summary = run_sync(tmp_path, mcp, db)
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert summary["moved"] == 0
    assert summary["gone"] == 0
    assert summary["pending"] == 1
    assert entry["pending"] is True
    assert not entry.get("gone")
    assert len(move_attempts) == 2
    assert len(mcp.tool_calls("list_projects")) == 2


def test_daily_limit_resets_on_new_day(tmp_path, monkeypatch):
    db = make_db(tmp_path)
    add_task(db, "t_abc")
    mcp = FakeMcp()
    clock = [1_800_000_000.0]
    monkeypatch.setattr(sync.time, "time", lambda: clock[0])
    run_sync(tmp_path, mcp, db)
    add_comment(db, "t_abc", "alfred", "Next day note")
    state = load_state(tmp_path)
    day_before = state["meta"]["pacer"]["day"]
    state["meta"]["pacer"]["day_items"] = 1000
    (tmp_path / "state.json").write_text(json.dumps(state), "utf-8")
    summary = run_sync(tmp_path, mcp, db, cfg_overrides={"daily_item_limit": 1000})
    assert summary["paced"] == 1
    assert summary["commented"] == 0
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert entry["pending"] is False
    assert "last_error" not in entry

    clock[0] += 86400
    summary = run_sync(tmp_path, mcp, db, cfg_overrides={"daily_item_limit": 1000})
    assert summary["paced"] == 0
    assert summary["commented"] == 1
    state = load_state(tmp_path)
    assert state["meta"]["pacer"]["day"] != day_before
    assert state["meta"]["pacer"]["day_items"] == 1
    assert state["meta"]["pacer"]["tokens"] == 29.0


def test_complete_on_done_per_item_failure_only_that_card_pending(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t1", "One", status="done")
    add_task(db, "t2", "Two", status="done")
    mcp = FakeMcp()
    run_sync(tmp_path, mcp, db)
    state = load_state(tmp_path)
    ot1 = state["tasks"]["default:t1"]["ot_id"]
    mcp.fail_complete_ids.add(ot1)
    summary = run_sync(tmp_path, mcp, db, cfg_overrides={"complete_on_done": True})
    state = load_state(tmp_path)
    assert summary["completed"] == 1
    assert summary["pending"] == 1
    assert state["tasks"]["default:t1"]["pending"] is True
    assert not state["tasks"]["default:t1"].get("completed")
    assert "complete rejected" in state["tasks"]["default:t1"]["last_error"]
    assert state["tasks"]["default:t2"]["completed"] is True
    assert state["tasks"]["default:t2"]["pending"] is False

    mcp.fail_complete_ids.clear()
    summary = run_sync(tmp_path, mcp, db, cfg_overrides={"complete_on_done": True})
    state = load_state(tmp_path)
    assert summary["completed"] == 1
    assert summary["pending"] == 0
    assert state["tasks"]["default:t1"]["completed"] is True
    assert state["tasks"]["default:t1"]["pending"] is False


def test_batch_create_and_move_chunk_by_max_items(tmp_path):
    db = make_db(tmp_path)
    for i in range(51):
        add_task(db, f"c{i:03d}", f"Title {i}")
    mcp = FakeMcp()
    overrides = {
        "max_tasks_per_tick": 100,
        "write_calls_per_minute": 500,
        "daily_item_limit": 5000,
        "max_items_per_call": 50,
    }
    summary = run_sync(tmp_path, mcp, db, cfg_overrides=overrides)
    creates = mcp.tool_calls("create_tasks")
    assert summary["created"] == 51
    assert [len(c["items"]) for c in creates] == [50, 1]
    create_ids = [c["client_request_id"] for c in creates]
    assert len(set(create_ids)) == 2
    assert all(len(rid) <= 100 for rid in create_ids)
    for i in range(51):
        set_status(db, f"c{i:03d}", "running")
    summary = run_sync(tmp_path, mcp, db, cfg_overrides=overrides)
    moves = mcp.tool_calls("move_tasks")
    assert summary["moved"] == 51
    assert summary["pending"] == 0
    assert [len(m["ids"]) for m in moves] == [50, 1]


def test_batch_create_request_id_deterministic_on_retry(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t1", "One")
    add_task(db, "t2", "Two")
    mcp = FakeMcp()
    orig_call_tool = mcp.call_tool
    attempts: list[str] = []

    def wrapped(name, arguments):
        if name == "create_tasks":
            attempts.append(arguments["client_request_id"])
            if len(attempts) == 1:
                raise sync.McpError("HTTP 503", code=503)
        return orig_call_tool(name, arguments)

    mcp.call_tool = wrapped
    summary = run_sync(tmp_path, mcp, db)
    assert summary["created"] == 0
    assert summary["pending"] == 2
    summary = run_sync(tmp_path, mcp, db)
    assert summary["created"] == 2
    assert attempts == [attempts[0], attempts[0]]
    assert attempts[0].startswith("hermes-kanban-default-batch-")
    assert len(attempts[0]) <= 100


def test_add_comment_one_call_per_new_comment(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc")
    mcp = FakeMcp()
    run_sync(tmp_path, mcp, db)
    ot_id = load_state(tmp_path)["tasks"]["default:t_abc"]["ot_id"]
    add_comment(db, "t_abc", "alfred", "First new note")
    add_comment(db, "t_abc", "scout", "Second new note")
    summary = run_sync(tmp_path, mcp, db)
    calls = mcp.tool_calls("add_comment")
    assert len(calls) == 2
    assert all(set(c) == {"task_id", "body", "id"} for c in calls)
    assert [c["body"] for c in calls] == [
        "**alfred**: First new note",
        "**scout**: Second new note",
    ]
    assert all(c["task_id"] == ot_id for c in calls)
    assert summary["commented"] == 2
    assert mcp.comments_for(ot_id) == [
        "**alfred**: First new note",
        "**scout**: Second new note",
    ]


def test_pacing_and_cache_defaults_in_all_config_places():
    import re

    expected = {
        "project_cache_ttl_seconds": 900,
        "write_calls_per_minute": 30,
        "max_items_per_call": 50,
        "daily_item_limit": 1000,
        "retry_backoff_seconds": 15,
        "retry_backoff_max_seconds": 900,
        "hook_budget_seconds": 3.0,
        "cli_timeout_seconds": 30,
        "prune_archived_after_seconds": 604800,
        "max_gone_entries": 200,
        "gone_retention_seconds": 2592000,
    }
    loaded = sync.load_defaults()
    raw_json = json.loads((PLUGIN_DIR / "config.defaults.json").read_text("utf-8"))
    yaml_text = (PLUGIN_DIR / "plugin.yaml").read_text("utf-8")
    for key, value in expected.items():
        assert sync.DEFAULTS_FALLBACK[key] == value, key
        assert raw_json[key] == value, key
        assert loaded[key] == value, key
        block = re.search(rf"(?ms)^  {re.escape(key)}:\n(.*?)(?=^  \w|\Z)", yaml_text)
        assert block, key
        default = re.search(r"(?m)^    default:\s*(\S+)\s*$", block.group(1))
        assert default, key
        assert default.group(1) == str(value), key


# --------------------------------------------------------------------------
# Bug reproductions (expected to fail until sync.py is fixed)


def test_long_board_single_card_request_ids_stay_unique(tmp_path):
    db = make_db(tmp_path)
    board = "b" * 85
    add_task(db, "t_aaa", "One")
    mcp = FakeMcp()
    cfg = make_cfg(tmp_path, board=board)

    def run():
        engine = sync.SyncEngine(
            cfg,
            client=mcp,
            db_path=db,
            state_path=tmp_path / "state.json",
            token=TOKEN,
        )
        return engine.reconcile(board=board)

    run()
    add_task(db, "t_bbb", "Two")
    run()
    tasks = load_state(tmp_path)["tasks"]
    assert tasks[f"{board}:t_aaa"]["ot_id"] != tasks[f"{board}:t_bbb"]["ot_id"]
    assert len(mcp.tasks) == 2


def test_long_board_batch_request_ids_stay_unique(tmp_path):
    db = make_db(tmp_path)
    board = "b" * 80
    for i in range(101):
        add_task(db, f"t{i:03d}", f"Title {i}")
    mcp = FakeMcp()
    cfg = make_cfg(
        tmp_path,
        board=board,
        max_tasks_per_tick=200,
        write_calls_per_minute=500,
    )
    engine = sync.SyncEngine(
        cfg,
        client=mcp,
        db_path=db,
        state_path=tmp_path / "state.json",
        token=TOKEN,
    )
    engine.reconcile(board=board)
    tasks = load_state(tmp_path)["tasks"]
    ot_ids = [entry["ot_id"] for entry in tasks.values()]
    assert len(set(ot_ids)) == 101
    assert len(mcp.tasks) == 101


def test_long_board_recreate_preserves_r_suffix(tmp_path):
    db = make_db(tmp_path)
    board = "b" * 80
    add_task(db, "t_abc", "One")
    mcp = FakeMcp()
    cfg = make_cfg(tmp_path, board=board)

    def run():
        engine = sync.SyncEngine(
            cfg,
            client=mcp,
            db_path=db,
            state_path=tmp_path / "state.json",
            token=TOKEN,
        )
        return engine.reconcile(board=board)

    run()
    old_ot = load_state(tmp_path)["tasks"][f"{board}:t_abc"]["ot_id"]
    mcp.delete_task(old_ot)
    set_status(db, "t_abc", "running")
    run()
    assert load_state(tmp_path)["tasks"][f"{board}:t_abc"]["gone"] is True
    add_comment(db, "t_abc", "alfred", "Still working on it")
    run()
    creates = mcp.tool_calls("create_tasks")
    assert creates[-1]["client_request_id"].endswith("-r1")
    entry = load_state(tmp_path)["tasks"][f"{board}:t_abc"]
    assert not entry.get("gone")
    assert entry["ot_id"] and entry["ot_id"] != old_ot


def test_jsonrpc_rate_limited_error_sets_flag(monkeypatch):
    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "error": {
                        "code": "rate_limited",
                        "message": "slow down",
                        "data": {"retry_after": 9},
                    },
                }
            ).encode("utf-8")

    monkeypatch.setattr(
        sync.urllib.request, "urlopen", lambda req, timeout=None: FakeResponse()
    )
    client = sync.McpClient("https://example.invalid/mcp", TOKEN)
    with pytest.raises(sync.McpError) as ei:
        client._rpc("tools/call", {})
    exc = ei.value
    assert exc.code == "rpc"
    assert exc.rate_limited is True
    assert sync.is_rate_limited_error(exc) is True


# --------------------------------------------------------------------------
# 0.3.0 hardening tests

# ---- A) per-task hooks cheap, single-card only


def test_claimed_hook_does_not_complete_other_card(tmp_path, monkeypatch):
    db = make_db(tmp_path)
    add_task(db, "A", "Card A", status="running")
    add_task(db, "B", "Card B", status="ready")
    mcp = FakeMcp()
    cfg = make_cfg(tmp_path, token_env="TEST_HOOK_TOKEN")
    monkeypatch.setenv("TEST_HOOK_TOKEN", TOKEN)
    monkeypatch.setenv("HERMES_KANBAN_DB", str(db))
    monkeypatch.setattr(sync, "_CTX_CONFIG", cfg)
    monkeypatch.setattr(sync, "McpClient", lambda *a, **k: mcp)
    complete_calls = []

    def fake_complete(self, *args, **kwargs):
        complete_calls.append(args)
        return True, "completed"

    monkeypatch.setattr(sync.SyncEngine, "_complete_hermes_card", fake_complete)
    sync.handle_dispatch_tick(board="default")
    state = load_state(tmp_path)
    ot_a = state["tasks"]["default:A"]["ot_id"]
    ot_b = state["tasks"]["default:B"]["ot_id"]
    mcp.tasks[ot_b]["completed"] = True
    mcp.tasks[ot_b]["completed_at"] = "2026-12-21T13:05:00Z"
    before_b = json.loads(json.dumps(state["tasks"]["default:B"]))
    add_comment(db, "A", "alfred", "A note")
    mcp.calls.clear()
    sync.handle_claimed(board="default", task_id="A")
    assert complete_calls == []
    assert mcp.tool_calls("list_tasks") == []
    comments = mcp.tool_calls("add_comment")
    assert [c["task_id"] for c in comments] == [ot_a]
    assert load_state(tmp_path)["tasks"]["default:B"] == before_b


def test_completed_hook_marks_reverse_dirty_and_syncs_card(tmp_path, monkeypatch):
    db = make_db(tmp_path)
    add_task(db, "t_abc", "Card", status="todo")
    mcp = FakeMcp()
    cfg = make_cfg(tmp_path, token_env="TEST_HOOK_TOKEN")
    monkeypatch.setenv("TEST_HOOK_TOKEN", TOKEN)
    monkeypatch.setenv("HERMES_KANBAN_DB", str(db))
    monkeypatch.setattr(sync, "_CTX_CONFIG", cfg)
    monkeypatch.setattr(sync, "McpClient", lambda *a, **k: mcp)
    sync.handle_dispatch_tick(board="default")
    ot_id = load_state(tmp_path)["tasks"]["default:t_abc"]["ot_id"]
    set_status(db, "t_abc", "done", result="finished")
    sync.handle_completed(board="default", task_id="t_abc")
    state = load_state(tmp_path)
    assert state["meta"].get("reverse_dirty") is True
    assert state["tasks"]["default:t_abc"]["last_status"] == "done"
    assert state["tasks"]["default:t_abc"]["section"] == "Done"
    assert mcp.section_name(ot_id) == "Done"
    assert mcp.tool_calls("complete_tasks") == []


def test_task_scoped_reconcile_uses_hook_budget(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc")
    mcp = FakeMcp()
    mcp.deadline = time.monotonic() + 100.0
    start = time.monotonic()
    engine = sync.SyncEngine(
        make_cfg(tmp_path, budget_seconds=100.0, hook_budget_seconds=3.0),
        client=mcp,
        db_path=db,
        state_path=tmp_path / "state.json",
        token=TOKEN,
    )
    engine.reconcile(board="default", task_id="t_abc")
    assert engine.deadline <= start + 3.1
    assert mcp.deadline == engine.deadline
    # an explicit smaller deadline injection is preserved
    small = time.monotonic() + 0.5
    mcp2 = FakeMcp()
    mcp2.deadline = small
    engine2 = sync.SyncEngine(
        make_cfg(tmp_path, budget_seconds=100.0, hook_budget_seconds=3.0),
        client=mcp2,
        db_path=db,
        state_path=tmp_path / "state.json",
        deadline=small,
        token=TOKEN,
    )
    engine2.reconcile(board="default", task_id="t_abc")
    assert engine2.deadline == small
    assert mcp2.deadline == small


def test_scoped_reconcile_never_runs_reverse_even_if_requested(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc", status="ready")
    mcp = FakeMcp()
    completer = FakeCompleter(db)
    cfg = make_cfg(tmp_path)
    engine = sync.SyncEngine(
        cfg,
        client=mcp,
        db_path=db,
        state_path=tmp_path / "state.json",
        token=TOKEN,
        complete_card=completer,
    )
    engine.reconcile(board="default")
    ot_id = load_state(tmp_path)["tasks"]["default:t_abc"]["ot_id"]
    mcp.tasks[ot_id]["completed"] = True
    summary = engine.reconcile(board="default", task_id="t_abc", reverse=True)
    assert completer.calls == []
    assert summary["reverse_completed"] == 0
    assert "rev_done" not in load_state(tmp_path)["tasks"]["default:t_abc"]


# ---- B) lock released during MCP / subprocess, bounded wait, delta merge


def test_flock_is_free_during_mcp_call(tmp_path):
    import fcntl

    db = make_db(tmp_path)
    add_task(db, "t_abc")
    lock_path = tmp_path / "state.json.lock"

    class ProbeMcp(FakeMcp):
        def __init__(self):
            super().__init__()
            self.lock_free = None

        def call_tool(self, name, arguments):
            if self.lock_free is None:
                fd = open(lock_path, "a+")
                try:
                    fcntl.flock(fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self.lock_free = True
                    fcntl.flock(fd.fileno(), fcntl.LOCK_UN)
                except BlockingIOError:
                    self.lock_free = False
                finally:
                    fd.close()
            return super().call_tool(name, arguments)

    mcp = ProbeMcp()
    run_sync(tmp_path, mcp, db)
    assert mcp.lock_free is True


def test_slow_client_past_budget_leaves_no_lock_held(tmp_path):
    import fcntl

    db = make_db(tmp_path)

    class SlowMcp(FakeMcp):
        def call_tool(self, name, arguments):
            time.sleep(0.2)
            return super().call_tool(name, arguments)

    start = time.monotonic()
    run_sync(tmp_path, SlowMcp(), db, cfg_overrides={"budget_seconds": 0.05})
    assert time.monotonic() - start >= 0.18
    fd = open(tmp_path / "state.json.lock", "a+")
    try:
        fcntl.flock(fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fd.fileno(), fcntl.LOCK_UN)
    finally:
        fd.close()


def test_load_locked_and_mutate_wait_is_bounded(tmp_path):
    import fcntl

    store = sync.StateStore(tmp_path / "state.json")
    lock_path = tmp_path / "state.json.lock"
    holder = open(lock_path, "a+")
    fcntl.flock(holder.fileno(), fcntl.LOCK_EX)
    try:
        started = time.monotonic()
        assert store.load_locked(wait=0.1) is None
        assert time.monotonic() - started < 1.0
        started = time.monotonic()
        assert store.mutate(lambda state: True, wait=0.1) is None
        assert time.monotonic() - started < 1.0
    finally:
        fcntl.flock(holder.fileno(), fcntl.LOCK_UN)
        holder.close()


def test_save_merge_preserves_concurrent_state_changes(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t1", "One")
    add_task(db, "t3", "Three")
    mcp = FakeMcp()
    run_sync(tmp_path, mcp, db)
    add_task(db, "t2", "Two")
    state_file = tmp_path / "state.json"

    class MergingMcp(FakeMcp):
        def __init__(self):
            super().__init__()
            self.did = False

        def call_tool(self, name, arguments):
            if name == "create_tasks" and not self.did:
                self.did = True
                current = json.loads(state_file.read_text("utf-8"))
                current["tasks"]["default:t1"]["concurrent_note"] = "keep"
                current["tasks"]["default:t3"]["concurrent_note"] = "keep3"
                current["meta"]["concurrent_flag"] = True
                state_file.write_text(json.dumps(current), "utf-8")
            return super().call_tool(name, arguments)

    run_sync(tmp_path, MergingMcp(), db)
    state = load_state(tmp_path)
    assert state["tasks"]["default:t1"]["concurrent_note"] == "keep"
    assert state["tasks"]["default:t3"]["concurrent_note"] == "keep3"
    assert state["meta"]["concurrent_flag"] is True
    assert state["tasks"]["default:t2"]["ot_id"]


# ---- C) CLI fallback bounded + verified flags


def test_cli_fallback_exact_argv_and_bounded_timeout(tmp_path, monkeypatch):
    from types import SimpleNamespace

    db = make_db(tmp_path)
    engine = sync.SyncEngine(
        make_cfg(tmp_path, cli_timeout_seconds=30),
        client=FakeMcp(),
        db_path=db,
        state_path=tmp_path / "state.json",
        token=TOKEN,
    )
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(sync, "_load_hermes_kanban_api", lambda: (None, None))
    monkeypatch.setattr(sync.shutil, "which", lambda name: "/usr/bin/hermes")
    monkeypatch.setattr(sync.subprocess, "run", fake_run)

    engine.deadline = time.monotonic() + 100
    ok, _ = engine._complete_hermes_card("boardx", "t_1", "Done text", {"b": 2, "a": 1})
    assert ok is True
    cmd, kwargs = calls[-1]
    assert cmd == [
        "/usr/bin/hermes",
        "kanban",
        "--board",
        "boardx",
        "complete",
        "t_1",
        "--result",
        "Done text",
        "--summary",
        "Done text",
        "--metadata",
        '{"a": 1, "b": 2}',
    ]
    assert "--force" not in cmd
    assert kwargs["timeout"] == 30
    assert kwargs.get("capture_output") is True
    assert kwargs.get("text") is True

    engine.deadline = time.monotonic() + 5
    engine._complete_hermes_card("boardx", "t_1", "Done text", {})
    timeout = calls[-1][1]["timeout"]
    assert 1.0 <= timeout <= 5.0

    engine.deadline = time.monotonic() + 0.1
    engine._complete_hermes_card("boardx", "t_1", "Done text", {})
    assert calls[-1][1]["timeout"] == 1.0


def test_inprocess_kanban_api_is_primary_over_cli(tmp_path, monkeypatch):
    db = make_db(tmp_path)
    recorded = {}

    class FakeKB:
        class LiveClaimError(Exception):
            pass

        class EmptyCompletionError(Exception):
            pass

        @staticmethod
        def complete_task(
            conn, task_id, *, result=None, summary=None, metadata=None, force=None
        ):
            recorded.update(
                task_id=task_id,
                result=result,
                summary=summary,
                metadata=metadata,
                force=force,
            )
            return True

    class FakeConn:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class FakeKBC:
        @staticmethod
        def connect_closing(db_path=None):
            recorded["db_path"] = db_path
            return FakeConn()

    monkeypatch.setattr(sync, "_load_hermes_kanban_api", lambda: (FakeKB, FakeKBC))
    monkeypatch.setattr(sync.shutil, "which", lambda name: None)

    def fail_run(*args, **kwargs):
        raise AssertionError("CLI must not be called when in-process API imports")

    monkeypatch.setattr(sync.subprocess, "run", fail_run)
    engine = sync.SyncEngine(
        make_cfg(tmp_path),
        client=FakeMcp(),
        db_path=db,
        state_path=tmp_path / "state.json",
        token=TOKEN,
    )
    ok, _ = engine._complete_hermes_card("default", "t_abc", "R", {"x": 1})
    assert ok is True
    assert recorded["force"] is False
    assert recorded["metadata"] == {"x": 1}
    assert recorded["result"] == "R"
    assert recorded["summary"] == "R"


# ---- D1) redaction + file modes


def test_state_and_log_modes_and_nested_dirs(tmp_path):
    import os
    import stat

    db = make_db(tmp_path)
    add_task(db, "t_abc")
    state_file = tmp_path / "nested" / "state.json"
    log_file = tmp_path / "logs" / "deep" / "sync.log"
    cfg = make_cfg(tmp_path, state_file=str(state_file), log_file=str(log_file))
    engine = sync.SyncEngine(cfg, client=FakeMcp(), db_path=db, token=TOKEN)
    engine.reconcile(board="default")
    assert stat.S_IMODE(os.stat(state_file).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(log_file).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(state_file.parent).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(log_file.parent).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(log_file.parent.parent).st_mode) == 0o700


def test_errors_redacted_in_state_and_log(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc")
    mcp = FakeMcp()
    secret_hex = "a" * 40
    mcp.fail_tools["create_tasks"] = sync.McpError(
        f"boom token={TOKEN} sk-abcdefghijklmnop1234567890 {secret_hex}",
        code=503,
    )
    run_sync(tmp_path, mcp, db)
    state_text = (tmp_path / "state.json").read_text("utf-8")
    log_text = (tmp_path / "sync.log").read_text("utf-8")
    for blob in (state_text, log_text):
        assert TOKEN not in blob
        assert "sk-abcdefghijklmnop1234567890" not in blob
        assert secret_hex not in blob
    assert load_state(tmp_path)["tasks"]["default:t_abc"]["last_error"]


def test_reverse_failure_reason_redacted(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc", status="ready")
    mcp = FakeMcp()
    secret_hex = "b" * 40
    completer = FakeCompleter(db, allow=False)
    run_sync(tmp_path, mcp, db, complete_card=completer)
    ot_id = load_state(tmp_path)["tasks"]["default:t_abc"]["ot_id"]
    mcp.tasks[ot_id]["completed"] = True

    def failing(board, task_id, result_text, metadata):
        return False, f"nope token={TOKEN} sk-abcdefghijklmnop123456789 {secret_hex}"

    run_sync(tmp_path, mcp, db, complete_card=failing)
    state_text = (tmp_path / "state.json").read_text("utf-8")
    log_text = (tmp_path / "sync.log").read_text("utf-8")
    for blob in (state_text, log_text):
        assert TOKEN not in blob
        assert "sk-abcdefghijklmnop123456789" not in blob
        assert secret_hex not in blob
    assert load_state(tmp_path)["tasks"]["default:t_abc"]["reverse_pending"] is True


# ---- D2) pruning + marker caps + idle tick


def test_prune_drops_deleted_card_entry(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_gone", "Gone")
    mcp = FakeMcp()
    run_sync(tmp_path, mcp, db)
    conn = sqlite3.connect(db)
    conn.execute("DELETE FROM tasks WHERE id = 't_gone'")
    conn.commit()
    conn.close()
    summary = run_sync(tmp_path, mcp, db)
    assert "default:t_gone" not in load_state(tmp_path)["tasks"]
    assert summary["pruned"] >= 1
    log = (tmp_path / "sync.log").read_text("utf-8")
    assert f"pruned={summary['pruned']}" in log


def test_prune_drops_old_archived_entry(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_arch", "Arch")
    mcp = FakeMcp()
    run_sync(tmp_path, mcp, db)
    set_status(db, "t_arch", "archived")
    state = load_state(tmp_path)
    state["tasks"]["default:t_arch"]["synced_at"] = int(time.time()) - 700000
    (tmp_path / "state.json").write_text(json.dumps(state), "utf-8")
    summary = run_sync(tmp_path, mcp, db)
    assert "default:t_arch" not in load_state(tmp_path)["tasks"]
    assert summary["pruned"] >= 1


def test_prune_gone_cap_keeps_newest(tmp_path):
    db = make_db(tmp_path)
    for i in range(3):
        add_task(db, f"g{i}", f"Card g{i}")
    mcp = FakeMcp()
    run_sync(tmp_path, mcp, db)
    state = load_state(tmp_path)
    now = int(time.time())
    for i in range(3):
        entry = state["tasks"][f"default:g{i}"]
        entry.update(
            {
                "gone": True,
                "gone_at": now - 100 + i,
                "gone_status": "todo",
                "gone_title": f"Card g{i}",
            }
        )
    (tmp_path / "state.json").write_text(json.dumps(state), "utf-8")
    summary = run_sync(
        tmp_path,
        mcp,
        db,
        cfg_overrides={"max_gone_entries": 2, "gone_retention_seconds": 100000},
    )
    tasks = load_state(tmp_path)["tasks"]
    assert "default:g0" not in tasks
    assert "default:g1" in tasks
    assert "default:g2" in tasks
    assert summary["pruned"] >= 1


def test_prune_gone_retention_except_card_still_on_board(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_active", "Active")
    add_task(db, "t_arch", "Archived")
    mcp = FakeMcp()
    run_sync(tmp_path, mcp, db)
    state = load_state(tmp_path)
    now = int(time.time())
    for tid, title in (("t_active", "Active"), ("t_arch", "Archived")):
        entry = state["tasks"][f"default:{tid}"]
        entry.update(
            {
                "gone": True,
                "gone_at": now - 1000,
                "gone_status": "todo",
                "gone_title": title,
                "synced_at": now,
            }
        )
    set_status(db, "t_arch", "archived")
    (tmp_path / "state.json").write_text(json.dumps(state), "utf-8")
    summary = run_sync(tmp_path, mcp, db, cfg_overrides={"gone_retention_seconds": 100})
    tasks = load_state(tmp_path)["tasks"]
    assert "default:t_active" in tasks
    assert "default:t_arch" not in tasks
    assert summary["pruned"] >= 1


def test_prune_seen_marker_caps(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc", "Cap")
    mcp = FakeMcp()
    run_sync(tmp_path, mcp, db)
    state = load_state(tmp_path)
    entry = state["tasks"]["default:t_abc"]
    entry["seen"] = [f"unmapped:n{i:03d}" for i in range(45)] + [
        f"comment:{i}" for i in range(1, 101)
    ]
    (tmp_path / "state.json").write_text(json.dumps(state), "utf-8")
    summary = run_sync(tmp_path, mcp, db)
    seen = load_state(tmp_path)["tasks"]["default:t_abc"]["seen"]
    comments = [m for m in seen if m.startswith("comment:")]
    others = [m for m in seen if not m.startswith("comment:")]
    assert len(others) == 40
    assert others[0] == "unmapped:n005"
    assert others[-1] == "unmapped:n044"
    assert len(comments) == 80
    assert comments[0] == "comment:21"
    assert comments[-1] == "comment:100"
    assert seen == others + comments
    assert summary["pruned"] >= 25


def test_idle_full_tick_does_not_rewrite_state_or_log(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc", "Idle")
    mcp = FakeMcp()
    run_sync(tmp_path, mcp, db)
    state_file = tmp_path / "state.json"
    log_file = tmp_path / "sync.log"
    mtime = state_file.stat().st_mtime_ns
    log_before = log_file.read_text("utf-8")
    summary = run_sync(tmp_path, mcp, db)
    assert "pruned" not in summary
    assert state_file.stat().st_mtime_ns == mtime
    assert log_file.read_text("utf-8") == log_before


# ---- D3) safe adoption after state loss


def test_adoption_skips_completed_ot_task(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc", "Same title")
    mcp = FakeMcp()
    mcp.tasks["ot-done"] = {
        "id": "ot-done",
        "title": "Same title",
        "description": "Body\n\nHermes card t_abc",
        "project_id": PROJECT_ID,
        "section_id": TODO_ID,
        "completed": True,
        "completed_at": "2026-12-21T12:00:00Z",
    }
    summary = run_sync(tmp_path, mcp, db)
    assert summary["created"] == 1
    assert len(mcp.tool_calls("create_tasks")) == 1
    assert load_state(tmp_path)["tasks"]["default:t_abc"]["ot_id"] != "ot-done"


def test_adoption_requires_footer_and_title(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc", "Same title")
    mcp = FakeMcp()
    mcp.tasks["ot-nofoot"] = {
        "id": "ot-nofoot",
        "title": "Same title",
        "description": "just a body without footer",
        "project_id": PROJECT_ID,
        "section_id": TODO_ID,
        "completed": False,
    }
    mcp.tasks["ot-mismatch"] = {
        "id": "ot-mismatch",
        "title": "Different title",
        "description": "Body\n\nHermes card t_abc",
        "project_id": PROJECT_ID,
        "section_id": TODO_ID,
        "completed": False,
    }
    summary = run_sync(tmp_path, mcp, db)
    assert summary["created"] == 1
    assert len(mcp.tool_calls("create_tasks")) == 1
    assert load_state(tmp_path)["tasks"]["default:t_abc"]["ot_id"] not in (
        "ot-nofoot",
        "ot-mismatch",
    )


def test_adoption_uses_matching_footer_and_title(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc", "Same title")
    mcp = FakeMcp()
    mcp.tasks["ot-adopt"] = {
        "id": "ot-adopt",
        "title": "Same title",
        "description": "Body\n\nHermes card t_abc",
        "project_id": PROJECT_ID,
        "section_id": TODO_ID,
        "completed": False,
    }
    summary = run_sync(tmp_path, mcp, db)
    assert summary["created"] == 0
    assert mcp.tool_calls("create_tasks") == []
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert entry["ot_id"] == "ot-adopt"
    assert entry["adopted"] is True


# ---- D4) Hermes card reopen


def test_reopen_card_clears_markers_and_posts_second_completion(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc", "Card", status="todo")
    mcp = FakeMcp()
    run_sync(tmp_path, mcp, db)
    ot_id = load_state(tmp_path)["tasks"]["default:t_abc"]["ot_id"]
    set_status(db, "t_abc", "done", result="first done")
    run_sync(tmp_path, mcp, db)
    assert mcp.section_name(ot_id) == "Done"
    assert [c for c in mcp.comments_for(ot_id) if c.startswith("Completed:")] == [
        "Completed: first done"
    ]
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert "status:done" in entry["seen"]
    assert entry["last_status"] == "done"

    set_status(db, "t_abc", "todo", result="")
    moves_before = len(mcp.tool_calls("move_tasks"))
    run_sync(tmp_path, mcp, db)
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert not entry.get("completed")
    assert "status:done" not in entry["seen"]
    assert "rev_done" not in entry
    assert "rev_done_reason" not in entry
    assert "rev_result" not in entry
    assert entry["reopen_gen"] == 1
    assert mcp.section_name(ot_id) == "To do"
    assert len(mcp.tool_calls("move_tasks")) > moves_before

    set_status(db, "t_abc", "done", result="second done")
    run_sync(tmp_path, mcp, db)
    completed = [c for c in mcp.comments_for(ot_id) if c.startswith("Completed:")]
    assert completed == ["Completed: first done", "Completed: second done"]


# ---- D5) auth errors at JSON-RPC envelope level


def test_auth_error_classification_matrix():
    assert sync._is_auth_error(http_status=401) is True
    assert sync._is_auth_error(http_status=403) is True
    assert sync._is_auth_error(code="unauthorized") is True
    assert sync._is_auth_error(code="forbidden") is True
    assert sync._is_auth_error(code="auth") is True
    assert sync._is_auth_error(code=401) is True
    assert sync._is_auth_error(message="token expired") is True
    assert sync._is_auth_error(message="Invalid token provided") is True
    assert sync._is_auth_error(message="HTTP 403 error") is True
    assert sync._is_auth_error(message="HTTP 401") is True
    assert sync._is_auth_error(code=500, message="server error") is False
    assert sync._is_auth_error(code="not_found", message="task not found") is False
    assert sync._is_auth_error(message="HTTP 1401 weird") is False


def test_jsonrpc_envelope_auth_error_warns_once(tmp_path, monkeypatch):
    db = make_db(tmp_path)
    add_task(db, "t_abc")

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "error": {"code": -32001, "message": "unauthorized"},
                }
            ).encode("utf-8")

    monkeypatch.setattr(
        sync.urllib.request, "urlopen", lambda req, timeout=None: FakeResponse()
    )
    client = sync.McpClient("https://example.invalid/mcp", TOKEN)
    with pytest.raises(sync.McpError) as ei:
        client._rpc("initialize", {})
    assert ei.value.auth is True

    engine = sync.SyncEngine(
        make_cfg(tmp_path),
        client=sync.McpClient("https://example.invalid/mcp", TOKEN),
        db_path=db,
        state_path=tmp_path / "state.json",
        token=TOKEN,
    )
    summary = engine.reconcile(board="default")
    assert summary["created"] == 0
    log1 = (tmp_path / "sync.log").read_text("utf-8")
    assert log1.count("rejected the token") == 1
    state = load_state(tmp_path)
    assert "default:t_abc" not in (state.get("tasks") or {})
    assert state["meta"]["warned"].get("auth_failed")

    engine2 = sync.SyncEngine(
        make_cfg(tmp_path),
        client=sync.McpClient("https://example.invalid/mcp", TOKEN),
        db_path=db,
        state_path=tmp_path / "state.json",
        token=TOKEN,
    )
    summary2 = engine2.reconcile(board="default")
    assert summary2["created"] == 0
    assert (tmp_path / "sync.log").read_text("utf-8") == log1
    state2 = load_state(tmp_path)
    assert "default:t_abc" not in (state2.get("tasks") or {})


# ---- D6) version bump + User-Agent + clientInfo


def test_version_and_client_identity_bumped(monkeypatch):
    yaml_text = (PLUGIN_DIR / "plugin.yaml").read_text("utf-8")
    assert "version: 0.3.0" in yaml_text
    captured = {}

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}).encode("utf-8")

    def fake_urlopen(req, timeout=None):
        captured["headers"] = {k.lower(): v for k, v in req.header_items()}
        captured["body"] = json.loads(req.data.decode("utf-8"))
        return FakeResponse()

    monkeypatch.setattr(sync.urllib.request, "urlopen", fake_urlopen)
    client = sync.McpClient("https://example.invalid/mcp", TOKEN)
    client._ensure_initialized()
    assert captured["headers"]["user-agent"] == "hermes-opentodo-kanban-sync/0.3.0"
    assert captured["body"]["params"]["clientInfo"]["version"] == "0.3.0"


# --------------------------------------------------------------------------
# Independent QA coverage for the 0.3.0 hardening pass


# ---- A) task-scoped reconcile / hooks


def test_scoped_reconcile_only_syncs_named_card_and_skips_prune(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "A", "Card A", status="todo")
    add_task(db, "B", "Card B", status="todo")
    mcp = FakeMcp()
    start = time.monotonic()
    engine = sync.SyncEngine(
        make_cfg(tmp_path, budget_seconds=100.0),
        client=mcp,
        db_path=db,
        state_path=tmp_path / "state.json",
        token=TOKEN,
    )
    summary = engine.reconcile(board="default", task_id="A")
    assert engine.deadline <= start + 3.1  # default hook_budget_seconds = 3.0
    assert summary["created"] == 1
    assert "pruned" not in summary
    state = load_state(tmp_path)
    assert "default:A" in state["tasks"]
    assert "default:B" not in state["tasks"]
    assert len(mcp.tasks) == 1

    # full tick syncs B too; deleting B's Hermes row and running a scoped tick
    # for A must leave B's state entry untouched (no pruning in scoped mode)
    run_sync(tmp_path, mcp, db)
    assert "default:B" in load_state(tmp_path)["tasks"]
    conn = sqlite3.connect(db)
    conn.execute("DELETE FROM tasks WHERE id = 'B'")
    conn.commit()
    conn.close()
    engine2 = sync.SyncEngine(
        make_cfg(tmp_path, budget_seconds=100.0),
        client=mcp,
        db_path=db,
        state_path=tmp_path / "state.json",
        token=TOKEN,
    )
    summary2 = engine2.reconcile(board="default", task_id="A")
    assert "pruned" not in summary2
    assert "default:B" in load_state(tmp_path)["tasks"]


def test_scoped_reconcile_does_not_adopt_or_sync_other_cards(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "A", "A title", status="todo")
    add_task(db, "B", "B title", status="todo")
    mcp = FakeMcp()
    mcp.tasks["ot-b"] = {
        "id": "ot-b",
        "title": "B title",
        "description": "Body\n\nHermes card B",
        "project_id": PROJECT_ID,
        "section_id": TODO_ID,
        "completed": False,
    }
    engine = sync.SyncEngine(
        make_cfg(tmp_path),
        client=mcp,
        db_path=db,
        state_path=tmp_path / "state.json",
        token=TOKEN,
    )
    summary = engine.reconcile(board="default", task_id="A")
    assert summary["created"] == 1
    creates = mcp.tool_calls("create_tasks")
    assert len(creates) == 1
    assert [item["title"] for item in creates[0]["items"]] == ["A title"]
    state = load_state(tmp_path)
    assert "default:A" in state["tasks"]
    assert "default:B" not in state["tasks"]
    assert state["tasks"]["default:A"]["ot_id"] != "ot-b"
    assert mcp.tasks["ot-b"]["title"] == "B title"
    assert len(mcp.tasks) == 2


def test_updated_and_blocked_hooks_sync_one_card_and_mark_dirty(tmp_path, monkeypatch):
    db = make_db(tmp_path)
    add_task(db, "A", "Card A", status="running")
    add_task(db, "B", "Card B", status="ready")
    mcp = FakeMcp()
    cfg = make_cfg(tmp_path, token_env="TEST_HOOK_TOKEN")
    monkeypatch.setenv("TEST_HOOK_TOKEN", TOKEN)
    monkeypatch.setenv("HERMES_KANBAN_DB", str(db))
    monkeypatch.setattr(sync, "_CTX_CONFIG", cfg)
    monkeypatch.setattr(sync, "McpClient", lambda *a, **k: mcp)
    complete_calls = []

    def fake_complete(self, *args, **kwargs):
        complete_calls.append(args)
        return True, "completed"

    monkeypatch.setattr(sync.SyncEngine, "_complete_hermes_card", fake_complete)
    sync.handle_dispatch_tick(board="default")
    state = load_state(tmp_path)
    ot_a = state["tasks"]["default:A"]["ot_id"]
    ot_b = state["tasks"]["default:B"]["ot_id"]
    before_b = json.loads(json.dumps(state["tasks"]["default:B"]))

    set_status(db, "A", "review")
    mcp.calls.clear()
    sync.handle_task_updated(board="default", task_id="A")
    state = load_state(tmp_path)
    assert not state["meta"].get("reverse_dirty")
    assert state["tasks"]["default:A"]["last_status"] == "review"
    assert state["tasks"]["default:B"] == before_b
    assert mcp.section_name(ot_a) == "In progress"
    assert mcp.tasks[ot_b]["section_id"] == TODO_ID
    assert complete_calls == []

    add_event(db, "A", "blocked", {"reason": "waiting on human"})
    set_status(db, "A", "blocked")
    mcp.tasks[ot_b]["completed"] = True
    before_b = json.loads(json.dumps(load_state(tmp_path)["tasks"]["default:B"]))
    mcp.calls.clear()
    sync.handle_blocked(board="default", task_id="A")
    state = load_state(tmp_path)
    assert state["meta"].get("reverse_dirty") is True
    assert state["tasks"]["default:A"]["last_status"] == "blocked"
    assert state["tasks"]["default:B"] == before_b
    assert "Blocked: waiting on human" in mcp.comments_for(ot_a)
    assert mcp.tool_calls("list_tasks") == []
    assert complete_calls == []


def test_dispatch_tick_hook_runs_reverse_and_pruning(tmp_path, monkeypatch):
    db = make_db(tmp_path)
    add_task(db, "A", "Ready card", status="ready")
    add_task(db, "B", "Gone card", status="todo")
    mcp = FakeMcp()
    cfg = make_cfg(tmp_path, token_env="TEST_HOOK_TOKEN")
    monkeypatch.setenv("TEST_HOOK_TOKEN", TOKEN)
    monkeypatch.setenv("HERMES_KANBAN_DB", str(db))
    monkeypatch.setattr(sync, "_CTX_CONFIG", cfg)
    monkeypatch.setattr(sync, "McpClient", lambda *a, **k: mcp)
    complete_calls = []

    def fake_complete(self, board, task_id, result_text, metadata):
        complete_calls.append((board, task_id))
        return True, "completed"

    monkeypatch.setattr(sync.SyncEngine, "_complete_hermes_card", fake_complete)
    sync.handle_dispatch_tick(board="default")
    state = load_state(tmp_path)
    ot_a = state["tasks"]["default:A"]["ot_id"]
    assert "default:B" in state["tasks"]
    mcp.tasks[ot_a]["completed"] = True
    mcp.tasks[ot_a]["completed_at"] = "2026-12-21T13:05:00Z"
    conn = sqlite3.connect(db)
    conn.execute("DELETE FROM tasks WHERE id = 'B'")
    conn.commit()
    conn.close()

    sync.handle_dispatch_tick(board="default")
    assert complete_calls == [("default", "A")]
    state = load_state(tmp_path)
    assert "default:B" not in state["tasks"]
    assert state["tasks"]["default:A"]["rev_done_reason"] == "reverse_completed"
    log = (tmp_path / "sync.log").read_text("utf-8")
    assert "pruned=" in log


# ---- B) state lock / delta merge


def test_state_store_save_stale_tmp_and_mutate_exception_unlocks(tmp_path):
    import fcntl
    import os
    import stat

    store = sync.StateStore(tmp_path / "sub" / "state.json")
    assert store.acquire(wait=0.5)
    store.release()
    store.path.parent.mkdir(parents=True, exist_ok=True)
    stale_tmp = store.path.with_suffix(store.path.suffix + f".tmp.{os.getpid()}")
    stale_tmp.write_text("stale garbage", "utf-8")
    os.chmod(stale_tmp, 0o644)

    store.save(
        {"version": 1, "project": {}, "tasks": {"a": {}}, "meta": {"warned": {}}}
    )
    assert not stale_tmp.exists()
    assert json.loads(store.path.read_text("utf-8"))["tasks"] == {"a": {}}
    assert stat.S_IMODE(os.stat(store.path).st_mode) == 0o600

    def boom(state):
        raise RuntimeError("mutate failed")

    with pytest.raises(RuntimeError, match="mutate failed"):
        store.mutate(boom)
    # state not partially saved and lock released on exception
    assert json.loads(store.path.read_text("utf-8"))["tasks"] == {"a": {}}
    fd = open(store.lock_path, "a+")
    try:
        fcntl.flock(fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fd.fileno(), fcntl.LOCK_UN)
    finally:
        fd.close()
    loaded = store.load_locked(wait=0.5)
    assert loaded is not None and "a" in loaded["tasks"]


def test_delta_merge_does_not_resurrect_concurrently_deleted_entry(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t1", "One")
    add_task(db, "t3", "Three")
    mcp = FakeMcp()
    run_sync(tmp_path, mcp, db)
    assert "default:t1" in load_state(tmp_path)["tasks"]
    add_task(db, "t2", "Two")
    state_file = tmp_path / "state.json"

    class DeletingMcp(FakeMcp):
        def __init__(self):
            super().__init__()
            self.did = False

        def call_tool(self, name, arguments):
            if name == "create_tasks" and not self.did:
                self.did = True
                current = json.loads(state_file.read_text("utf-8"))
                current["tasks"].pop("default:t1", None)
                state_file.write_text(json.dumps(current), "utf-8")
            return super().call_tool(name, arguments)

    run_sync(tmp_path, DeletingMcp(), db)
    state = load_state(tmp_path)
    assert "default:t2" in state["tasks"]
    assert "default:t1" not in state["tasks"]


# ---- C) CLI fallback


def test_cli_timeout_uses_config_and_redaction_via_import_failure(
    tmp_path, monkeypatch
):
    from types import SimpleNamespace

    db = make_db(tmp_path)
    engine = sync.SyncEngine(
        make_cfg(tmp_path, cli_timeout_seconds=7),
        client=FakeMcp(),
        db_path=db,
        state_path=tmp_path / "state.json",
        token=TOKEN,
    )
    calls = []
    results = [SimpleNamespace(returncode=0, stdout="", stderr="")]

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return results[0]

    monkeypatch.setattr(sync, "_load_hermes_kanban_api", lambda: (None, None))
    monkeypatch.setattr(sync.shutil, "which", lambda name: "/usr/bin/hermes")
    monkeypatch.setattr(sync.subprocess, "run", fake_run)
    engine.deadline = time.monotonic() + 100

    ok, _ = engine._complete_hermes_card("boardx", "t_1", "Done text", {"a": 1})
    assert ok is True
    assert len(calls) == 1
    assert calls[0][1]["timeout"] == 7
    assert "--force" not in calls[0][0]

    results[0] = SimpleNamespace(
        returncode=2,
        stdout="",
        stderr=f"failed token={TOKEN} sk-abcdefghijklmnop1234567890",
    )
    ok, reason = engine._complete_hermes_card("boardx", "t_1", "Done text", {})
    assert ok is False
    assert TOKEN not in reason
    assert "sk-abcdefghijklmnop1234567890" not in reason


def test_inprocess_api_exception_does_not_fall_back_to_cli(tmp_path, monkeypatch):
    db = make_db(tmp_path)
    engine = sync.SyncEngine(
        make_cfg(tmp_path),
        client=FakeMcp(),
        db_path=db,
        state_path=tmp_path / "state.json",
        token=TOKEN,
    )
    secret_hex = "e" * 40
    secret_msg = (
        f"api exploded token={TOKEN} sk-abcdefghijklmnop1234567890 {secret_hex}"
    )

    class FakeKB:
        class LiveClaimError(Exception):
            pass

        class EmptyCompletionError(Exception):
            pass

        @staticmethod
        def complete_task(*args, **kwargs):
            raise RuntimeError(secret_msg)

    class FakeConn:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class FakeKBC:
        @staticmethod
        def connect_closing(db_path=None):
            return FakeConn()

    def fail_run(*args, **kwargs):
        raise AssertionError("CLI must not be called on an in-process API exception")

    monkeypatch.setattr(sync, "_load_hermes_kanban_api", lambda: (FakeKB, FakeKBC))
    monkeypatch.setattr(sync.shutil, "which", lambda name: "/usr/bin/hermes")
    monkeypatch.setattr(sync.subprocess, "run", fail_run)
    ok, reason = engine._complete_hermes_card("default", "t_abc", "R", {})
    assert ok is False
    assert "kanban API error: RuntimeError" in reason
    for secret in (TOKEN, "sk-abcdefghijklmnop1234567890", secret_hex):
        assert secret not in reason
    log = (tmp_path / "sync.log").read_text("utf-8")
    assert "kanban API call failed (RuntimeError)" in log
    for secret in (TOKEN, "sk-abcdefghijklmnop1234567890", secret_hex):
        assert secret not in log


def test_inprocess_refusal_does_not_call_cli(tmp_path, monkeypatch):
    db = make_db(tmp_path)
    engine = sync.SyncEngine(
        make_cfg(tmp_path),
        client=FakeMcp(),
        db_path=db,
        state_path=tmp_path / "state.json",
        token=TOKEN,
    )

    class FakeKB:
        class LiveClaimError(Exception):
            pass

        class EmptyCompletionError(Exception):
            pass

        @staticmethod
        def complete_task(*args, **kwargs):
            return False

    class FakeConn:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class FakeKBC:
        @staticmethod
        def connect_closing(db_path=None):
            return FakeConn()

    def fail_run(*args, **kwargs):
        raise AssertionError("CLI must not be called on in-process refusal")

    monkeypatch.setattr(sync, "_load_hermes_kanban_api", lambda: (FakeKB, FakeKBC))
    monkeypatch.setattr(sync.shutil, "which", lambda name: "/usr/bin/hermes")
    monkeypatch.setattr(sync.subprocess, "run", fail_run)
    ok, reason = engine._complete_hermes_card("default", "t_abc", "R", {})
    assert ok is False
    assert "refused" in reason


# ---- D1) redaction across stored/logged error paths + modes


def test_redaction_covers_project_adoption_move_comment_auth_paths(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc", "Card")
    mcp = FakeMcp()
    secret_hex = "d" * 40
    secret_msg = f"failure token={TOKEN} sk-abcdefghijklmnop1234567890 {secret_hex}"

    def assert_clean():
        for name in ("state.json", "sync.log"):
            path = tmp_path / name
            if path.exists():
                blob = path.read_text("utf-8")
                assert TOKEN not in blob, name
                assert "sk-abcdefghijklmnop1234567890" not in blob, name
                assert secret_hex not in blob, name

    # project resolution error
    mcp.fail_tools["list_projects"] = sync.McpError(secret_msg, code=503)
    summary = run_sync(tmp_path, mcp, db)
    assert summary["created"] == 0
    assert_clean()
    assert TOKEN not in json.dumps(summary)

    # initial sync, then move error
    summary = run_sync(tmp_path, mcp, db)
    assert summary["created"] == 1
    set_status(db, "t_abc", "running")
    mcp.fail_tools["move_tasks"] = sync.McpError(secret_msg, code=503)
    summary = run_sync(tmp_path, mcp, db)
    assert summary["pending"] == 1
    assert_clean()
    assert "[redacted]" in load_state(tmp_path)["tasks"]["default:t_abc"]["last_error"]
    run_sync(tmp_path, mcp, db)  # retry succeeds

    # comment error
    add_comment(db, "t_abc", "alfred", "New note")
    mcp.fail_tools["add_comment"] = sync.McpError(secret_msg, code=503)
    summary = run_sync(tmp_path, mcp, db)
    assert summary["pending"] == 1
    assert_clean()

    # adoption failure (state loss -> card needs a new mapping)
    (tmp_path / "state.json").unlink()
    mcp.fail_tools["list_tasks"] = sync.McpError(
        secret_msg, code="not_found", payload={"error": "not_found"}
    )
    summary = run_sync(tmp_path, mcp, db)
    assert "adopt list_tasks" in summary["errors"][0]
    assert TOKEN not in json.dumps(summary)
    assert_clean()

    # auth failure warning includes only the excerpted error
    if (tmp_path / "state.json").exists():
        (tmp_path / "state.json").unlink()
    mcp.fail_tools["list_projects"] = sync.McpError(secret_msg, code=401, auth=True)
    summary = run_sync(tmp_path, mcp, db)
    assert summary["created"] == 0
    assert_clean()
    assert "rejected the token" in (tmp_path / "sync.log").read_text("utf-8")


def test_existing_loose_mode_state_and_log_become_0600(tmp_path):
    import os
    import stat

    db = make_db(tmp_path)
    add_task(db, "t_abc")
    state_file = tmp_path / "state.json"
    log_file = tmp_path / "sync.log"
    state_file.write_text("{}", "utf-8")
    log_file.write_text("old line\n", "utf-8")
    os.chmod(state_file, 0o666)
    os.chmod(log_file, 0o666)
    cfg = make_cfg(tmp_path, state_file=str(state_file), log_file=str(log_file))
    engine = sync.SyncEngine(cfg, client=FakeMcp(), db_path=db, token=TOKEN)
    engine.reconcile(board="default")
    assert stat.S_IMODE(os.stat(state_file).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(log_file).st_mode) == 0o600


# ---- D2) pruning edge cases


def test_prune_keeps_recent_archived_and_skips_on_db_failure(tmp_path, monkeypatch):
    db = make_db(tmp_path)
    add_task(db, "t_old_arch", "Old archived")
    add_task(db, "t_recent_arch", "Recent archived")
    mcp = FakeMcp()
    run_sync(tmp_path, mcp, db)
    state = load_state(tmp_path)
    now = int(time.time())
    state["tasks"]["default:t_old_arch"]["synced_at"] = now - 700000
    state["tasks"]["default:t_recent_arch"]["synced_at"] = now
    (tmp_path / "state.json").write_text(json.dumps(state), "utf-8")
    set_status(db, "t_old_arch", "archived")
    set_status(db, "t_recent_arch", "archived")
    summary = run_sync(tmp_path, mcp, db)
    tasks = load_state(tmp_path)["tasks"]
    assert "default:t_old_arch" not in tasks
    assert "default:t_recent_arch" in tasks
    assert summary["pruned"] >= 1

    # make t_recent_arch look deleted, but fail the status read prune depends on
    conn = sqlite3.connect(db)
    conn.execute("DELETE FROM tasks WHERE id = 't_recent_arch'")
    conn.commit()
    conn.close()

    def fail_statuses(path):
        raise sqlite3.OperationalError("db unavailable")

    monkeypatch.setattr(sync, "read_all_card_statuses", fail_statuses)
    summary = run_sync(tmp_path, mcp, db)
    assert "pruned" not in summary
    assert "default:t_recent_arch" in load_state(tmp_path)["tasks"]


# ---- D3) adoption multi-candidate


def test_adoption_skips_multiple_matching_candidates(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc", "Same title")
    mcp = FakeMcp()
    for ot_id in ("ot-one", "ot-two"):
        mcp.tasks[ot_id] = {
            "id": ot_id,
            "title": "Same title",
            "description": "Body\n\nHermes card t_abc",
            "project_id": PROJECT_ID,
            "section_id": TODO_ID,
            "completed": False,
        }
    summary = run_sync(tmp_path, mcp, db)
    assert summary["created"] == 1
    assert len(mcp.tool_calls("create_tasks")) == 1
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert entry["ot_id"] not in ("ot-one", "ot-two")
    assert not entry.get("adopted")


# ---- D4) reopen edge: completed OT task must not re-complete reopened card


def test_reopened_hermes_card_not_recompleted_by_completed_ot_task(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc", "Card", status="ready")
    mcp = FakeMcp()
    completer = FakeCompleter(db)
    run_sync(tmp_path, mcp, db, complete_card=completer)
    ot_id = load_state(tmp_path)["tasks"]["default:t_abc"]["ot_id"]
    mcp.tasks[ot_id]["completed"] = True
    mcp.tasks[ot_id]["completed_at"] = "2026-12-21T13:05:00Z"
    summary = run_sync(tmp_path, mcp, db, complete_card=completer)
    assert summary["reverse_completed"] == 1
    assert len(completer.calls) == 1
    assert task_status(db, "t_abc") == "done"

    # user reopens the Hermes card; the still-completed OT task must not
    # immediately re-complete it on the next full tick
    set_status(db, "t_abc", "ready")
    summary = run_sync(tmp_path, mcp, db, complete_card=completer)
    assert len(completer.calls) == 1
    assert task_status(db, "t_abc") == "ready"
    assert summary["reverse_completed"] == 0
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert entry.get("reopen_ot_id") == ot_id

    # a later full tick with the same completed OT task still does not
    # re-complete the reopened card
    summary = run_sync(tmp_path, mcp, db, complete_card=completer)
    assert len(completer.calls) == 1
    assert task_status(db, "t_abc") == "ready"
    assert summary["reverse_completed"] == 0
    assert "status:done" not in load_state(tmp_path)["tasks"]["default:t_abc"]["seen"]


def test_gone_reopened_entry_keeps_reopen_generation(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc", "Card", status="todo")
    mcp = FakeMcp()
    completer = FakeCompleter(db)
    run_sync(tmp_path, mcp, db, complete_card=completer)
    old_ot = load_state(tmp_path)["tasks"]["default:t_abc"]["ot_id"]
    set_status(db, "t_abc", "done", result="finished")
    run_sync(tmp_path, mcp, db, complete_card=completer)
    state = load_state(tmp_path)
    entry = state["tasks"]["default:t_abc"]
    assert entry["last_status"] == "done"
    assert "status:done" in entry["seen"]
    # simulate the OT task being gone while the entry still carries done evidence
    mcp.delete_task(old_ot)
    entry["gone"] = True
    entry["gone_at"] = int(time.time())
    entry["gone_status"] = "done"
    entry["gone_title"] = "Card"
    entry["completed"] = True
    (tmp_path / "state.json").write_text(json.dumps(state), "utf-8")

    set_status(db, "t_abc", "todo", result="")
    run_sync(tmp_path, mcp, db, complete_card=completer)
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert entry["reopen_gen"] == 1
    assert not entry.get("completed")
    assert "status:done" not in entry["seen"]
    assert "rev_done" not in entry and "rev_done_reason" not in entry
    assert entry["recreated"] == 1
    assert entry["ot_id"] and entry["ot_id"] != old_ot
    assert entry["last_status"] == "todo"
    assert mcp.section_name(entry["ot_id"]) == "To do"


def test_batch_recreate_uses_new_request_id(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t1", "One")
    add_task(db, "t2", "Two")
    mcp = FakeMcp()
    run_sync(tmp_path, mcp, db)
    first_request = mcp.tool_calls("create_tasks")[0]["client_request_id"]
    state = load_state(tmp_path)
    old_ids = {
        state["tasks"]["default:t1"]["ot_id"],
        state["tasks"]["default:t2"]["ot_id"],
    }
    for tid in ("t1", "t2"):
        entry = state["tasks"][f"default:{tid}"]
        entry["gone"] = True
        entry["gone_at"] = int(time.time())
        entry["gone_status"] = "old"
        entry["gone_title"] = "old"
    (tmp_path / "state.json").write_text(json.dumps(state), "utf-8")
    summary = run_sync(tmp_path, mcp, db)
    creates = mcp.tool_calls("create_tasks")
    assert len(creates) == 2
    second_request = creates[-1]["client_request_id"]
    assert second_request != first_request
    assert summary["created"] == 2
    state = load_state(tmp_path)
    new_ids = {
        state["tasks"]["default:t1"]["ot_id"],
        state["tasks"]["default:t2"]["ot_id"],
    }
    assert new_ids.isdisjoint(old_ids)
    assert all(not state["tasks"][f"default:{tid}"].get("gone") for tid in ("t1", "t2"))


def test_reverse_true_overrides_reverse_sync_false(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc", "Card", status="ready")
    mcp = FakeMcp()
    completer = FakeCompleter(db)
    engine = sync.SyncEngine(
        make_cfg(tmp_path, reverse_sync=False),
        client=mcp,
        db_path=db,
        state_path=tmp_path / "state.json",
        token=TOKEN,
        complete_card=completer,
    )
    engine.reconcile(board="default")
    ot_id = load_state(tmp_path)["tasks"]["default:t_abc"]["ot_id"]
    mcp.tasks[ot_id]["completed"] = True
    mcp.tasks[ot_id]["completed_at"] = "2026-12-21T13:05:00Z"
    summary = engine.reconcile(board="default", reverse=True)
    assert summary["reverse_completed"] == 1
    assert len(completer.calls) == 1
    assert task_status(db, "t_abc") == "done"


def test_prune_seen_cap_only_current_board_prefix(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc", "Card")
    mcp = FakeMcp()
    run_sync(tmp_path, mcp, db)
    state = load_state(tmp_path)
    state["tasks"]["other:t_abc"] = {
        "ot_id": "ot-other",
        "seen": [f"unmapped:x{i}" for i in range(45)],
    }
    state["tasks"]["default:t_abc"]["seen"] = [f"comment:{i}" for i in range(1, 101)]
    (tmp_path / "state.json").write_text(json.dumps(state), "utf-8")
    summary = run_sync(tmp_path, mcp, db)
    state = load_state(tmp_path)
    assert len(state["tasks"]["other:t_abc"]["seen"]) == 45
    assert (
        len(
            [
                m
                for m in state["tasks"]["default:t_abc"]["seen"]
                if m.startswith("comment:")
            ]
        )
        == 80
    )
    assert summary["pruned"] >= 20


def test_reverse_auth_failure_skips_prune_and_keeps_dirty(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc", "Card", status="ready")
    mcp = FakeMcp()
    completer = FakeCompleter(db)
    run_sync(tmp_path, mcp, db, complete_card=completer)
    state = load_state(tmp_path)
    state["tasks"]["default:dead"] = {"ot_id": "ot-dead", "seen": [], "pending": False}
    state["meta"]["reverse_dirty"] = True
    (tmp_path / "state.json").write_text(json.dumps(state), "utf-8")
    mcp.fail_tools["list_tasks"] = sync.McpError("HTTP 401", code=401, auth=True)
    summary = run_sync(tmp_path, mcp, db, complete_card=completer)
    state = load_state(tmp_path)
    assert "default:dead" in state["tasks"]
    assert state["meta"].get("reverse_dirty") is True
    assert "pruned" not in summary


def test_lock_file_created_with_0600_mode(tmp_path):
    import os
    import stat

    store = sync.StateStore(tmp_path / "sub" / "state.json")
    assert store.acquire(wait=0.5)
    try:
        assert stat.S_IMODE(os.stat(store.lock_path).st_mode) == 0o600
        assert stat.S_IMODE(os.stat(store.lock_path.parent).st_mode) == 0o700
    finally:
        store.release()
    assert store.load_locked(wait=0.5) is not None


# ---- D5) HTTP / JSON-RPC auth envelope


def test_rpc_http_and_envelope_auth_detection(monkeypatch):
    import io
    import urllib.error

    class FakeResponse:
        def __init__(self, payload):
            self.payload = payload

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return json.dumps(self.payload).encode("utf-8")

    def http_raiser(status, body):
        def fake_urlopen(req, timeout=None):
            raise urllib.error.HTTPError(
                "https://example.invalid/mcp", status, "err", {}, io.BytesIO(body)
            )

        return fake_urlopen

    for status, body in ((401, b""), (403, b'{"error": "forbidden"}')):
        monkeypatch.setattr(sync.urllib.request, "urlopen", http_raiser(status, body))
        client = sync.McpClient("https://example.invalid/mcp", TOKEN)
        with pytest.raises(sync.McpError) as ei:
            client._rpc("tools/call", {})
        assert ei.value.auth is True, (status, body)
        assert ei.value.code == status

    envelope_cases = [
        ({"code": "unauthorized", "message": "no"}, True),
        ({"code": "forbidden", "message": "no"}, True),
        ({"code": "auth", "message": "no"}, True),
        ({"code": 401, "message": "no"}, True),
        ({"code": 403, "message": "no"}, True),
        ({"code": -32001, "message": "unauthorized"}, True),
        ({"code": -32001, "message": "token expired"}, True),
        ({"code": -32001, "message": "invalid token"}, True),
        ({"code": -32001, "message": "HTTP 403"}, True),
        ({"code": None, "message": "forbidden"}, True),
        ({"code": 500, "message": "server error"}, False),
        ({"code": "not_found", "message": "task not found"}, False),
    ]
    for error, expected in envelope_cases:
        payload = {"jsonrpc": "2.0", "id": 1, "error": error}
        monkeypatch.setattr(
            sync.urllib.request,
            "urlopen",
            lambda req, timeout=None, payload=payload: FakeResponse(payload),
        )
        client = sync.McpClient("https://example.invalid/mcp", TOKEN)
        with pytest.raises(sync.McpError) as ei:
            client._rpc("tools/call", {})
        assert ei.value.auth is expected, error
        assert ei.value.code == "rpc"


def test_auth_error_mid_sync_leaves_entry_not_pending_and_warns_once(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc", "Card")
    mcp = FakeMcp()
    summary = run_sync(tmp_path, mcp, db)
    assert summary["created"] == 1
    add_comment(db, "t_abc", "alfred", "New note")
    mcp.fail_tools["add_comment"] = sync.McpError("HTTP 401", code=401, auth=True)

    summary = run_sync(tmp_path, mcp, db)
    assert summary["created"] == 0
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert entry["pending"] is False
    assert "last_error" not in entry
    assert load_state(tmp_path)["meta"]["warned"].get("auth_failed")
    log1 = (tmp_path / "sync.log").read_text("utf-8")
    assert log1.count("rejected the token") == 1

    mcp.fail_tools["add_comment"] = sync.McpError("HTTP 401", code=401, auth=True)
    summary = run_sync(tmp_path, mcp, db)
    assert summary["created"] == 0
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert entry["pending"] is False
    assert "last_error" not in entry
    assert (tmp_path / "sync.log").read_text("utf-8") == log1


# ---- D6) docs / config key consistency


def test_docs_and_config_keys_cover_all_hardening_settings():
    expected_keys = {
        "project_cache_ttl_seconds",
        "write_calls_per_minute",
        "max_items_per_call",
        "daily_item_limit",
        "retry_backoff_seconds",
        "retry_backoff_max_seconds",
        "hook_budget_seconds",
        "cli_timeout_seconds",
        "prune_archived_after_seconds",
        "max_gone_entries",
        "gone_retention_seconds",
    }
    raw_json = json.loads((PLUGIN_DIR / "config.defaults.json").read_text("utf-8"))
    assert set(sync.DEFAULTS_FALLBACK) == set(raw_json)
    assert expected_keys <= set(sync.DEFAULTS_FALLBACK)
    readme = (PLUGIN_DIR / "README.md").read_text("utf-8")
    changelog = (PLUGIN_DIR / "CHANGELOG.md").read_text("utf-8")
    assert "## 0.3.0" in changelog
    for key in expected_keys:
        assert key in readme, key
    for key in (
        "hook_budget_seconds",
        "cli_timeout_seconds",
        "prune_archived_after_seconds",
        "max_gone_entries",
        "gone_retention_seconds",
    ):
        assert key in changelog, key
