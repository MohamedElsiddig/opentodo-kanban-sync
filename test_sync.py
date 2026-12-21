"""pytest suite for opentodo-kanban-sync core (fake MCP transport, temp SQLite board)."""

from __future__ import annotations

import json
import sqlite3
import sys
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
                    code="not_found", payload={"error": "not_found", "ids": [tid]},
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
            return {"projects": [{
                "id": PROJECT_ID,
                "workspace_id": "ws-1",
                "untrusted_text": {"name": "Kanban"},
                "sections": [
                    {"id": TODO_ID, "untrusted_text": {"name": "To do"}},
                    {"id": IN_PROGRESS_ID, "untrusted_text": {"name": "In progress"}},
                    {"id": DONE_ID, "untrusted_text": {"name": "Done"}},
                ],
            }]}
        if name == "list_tasks":
            out = []
            for tid, t in self.tasks.items():
                if t.get("completed") and not arguments.get("include_completed"):
                    continue
                out.append({
                    "id": tid, "section_id": t["section_id"],
                    "untrusted_text": {"title": t["title"]},
                    "completed": bool(t.get("completed")),
                    "completed_at": t.get("completed_at"),
                })
            return {"tasks": out}
        if name == "create_tasks":
            out = []
            for item in arguments["items"]:
                rid = arguments.get("client_request_id")
                if rid and rid in self.request_ids:
                    out.append({"id": self.request_ids[rid], "status": "already"})
                    continue
                self._seq += 1
                tid = f"ot-{self._seq}"
                self.tasks[tid] = {
                    "id": tid, "title": item["title"], "description": item.get("description", ""),
                    "project_id": item.get("project_id"), "section_id": item.get("section_id"),
                    "assignee": item.get("assignee"), "completed": False,
                }
                if rid:
                    self.request_ids[rid] = tid
                out.append({"id": tid, "status": "created"})
            return {"changed": len(out), "results": out}
        if name == "move_tasks":
            self._require_present(arguments["ids"])
            for tid in arguments["ids"]:
                self.tasks[tid]["section_id"] = arguments.get("section_id")
                self.tasks[tid]["project_id"] = arguments.get("project_id")
            return {"changed": len(arguments["ids"]), "results": [{"id": i, "status": "moved"} for i in arguments["ids"]]}
        if name == "complete_tasks":
            self._require_present(arguments["ids"])
            for tid in arguments["ids"]:
                self.tasks[tid]["completed"] = True
                self.tasks[tid]["completed_at"] = "2026-12-21T12:00:00Z"
            return {"changed": len(arguments["ids"]), "results": [{"id": i, "status": "completed"} for i in arguments["ids"]]}
        if name == "add_comment":
            self._require_present([arguments["task_id"]])
            cid = arguments.get("id") or f"c-{self._seq}-{len(self.comments)}"
            if cid in self.comments:
                raise sync.McpError("the id you chose is already used; nothing was created",
                                    code="conflict", payload={"error": "conflict", "id": cid})
            self.comments[cid] = {"id": cid, "task_id": arguments["task_id"], "body": arguments["body"]}
            return {"changed": 1, "results": [{"id": cid, "status": "created"}]}
        raise AssertionError(f"unexpected tool {name}")

    def comments_for(self, task_id: str) -> list[str]:
        return [c["body"] for c in self.comments.values() if c["task_id"] == task_id]

    def section_name(self, task_id: str) -> str:
        sec = self.tasks[task_id]["section_id"]
        return {TODO_ID: "To do", IN_PROGRESS_ID: "In progress", DONE_ID: "Done"}[sec]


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


def add_task(db: Path, task_id: str, title: str = "Card", *, status: str = "todo",
             assignee: str = "alfred", body: str = "Do the thing", result: str = "") -> None:
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT OR REPLACE INTO tasks (id, title, body, assignee, status, result) VALUES (?,?,?,?,?,?)",
        (task_id, title, body, assignee, status, result),
    )
    conn.commit()
    conn.close()


def set_status(db: Path, task_id: str, status: str, *, result: str | None = None) -> None:
    conn = sqlite3.connect(db)
    if result is not None:
        conn.execute("UPDATE tasks SET status = ?, result = ? WHERE id = ?", (status, result, task_id))
    else:
        conn.execute("UPDATE tasks SET status = ? WHERE id = ?", (status, task_id))
    conn.commit()
    conn.close()


def add_comment(db: Path, task_id: str, author: str, body: str) -> None:
    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO task_comments (task_id, author, body) VALUES (?,?,?)", (task_id, author, body))
    conn.commit()
    conn.close()


def add_event(db: Path, task_id: str, kind: str, payload: dict) -> None:
    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO task_events (task_id, kind, payload) VALUES (?,?,?)",
                 (task_id, kind, json.dumps(payload)))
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
        "assignee_map": {"default": "Jarvis", "alfred": "Alfred", "scout": "Scout",
                         "scribe": "Scribe", "tutor": "Tutor"},
        "board": "default",
        "state_file": str(tmp_path / "state.json"),
        "log_file": str(tmp_path / "sync.log"),
        "budget_seconds": 10.0,
        "request_timeout": 3.0,
        "max_tasks_per_tick": 25,
        "complete_on_done": False,
        "reverse_sync": True,
    }
    cfg.update(overrides)
    return cfg


def run_sync(tmp_path: Path, mcp: FakeMcp, db: Path, *, token: str | None = TOKEN,
             cfg_overrides: dict | None = None, task_id: str | None = None,
             complete_card=None) -> dict:
    cfg = make_cfg(tmp_path, **(cfg_overrides or {}))
    engine = sync.SyncEngine(cfg, client=mcp, db_path=db, state_path=tmp_path / "state.json",
                             token=TOKEN if token is None else token,
                             complete_card=complete_card)
    return engine.reconcile(board="default", task_id=task_id)


class FakeCompleter:
    """Stub for the Hermes kanban complete call; flips the temp DB row like the real API."""

    def __init__(self, db: Path, *, allow: bool = True):
        self.db = db
        self.allow = allow
        self.calls: list[dict] = []

    def __call__(self, board: str, task_id: str, result_text: str, metadata: dict):
        self.calls.append({"board": board, "task_id": task_id, "result": result_text,
                           "metadata": metadata})
        if not self.allow:
            return False, "refused by kanban API"
        conn = sqlite3.connect(self.db)
        conn.execute("UPDATE tasks SET status = 'done', result = ? WHERE id = ? AND status != 'done'",
                     (result_text, task_id))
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
    add_task(db, "t_abc", "Fix the widget", assignee="alfred", body="Body text " + "x" * 1000)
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
    assert len(mcp.tool_calls("create_tasks")) == mcp2_calls_before  # adopted, not created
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
    completed_comments = [c for c in mcp.comments_for(ot_id) if c.startswith("Completed:")]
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
    assert not (tmp_path / "state.json").exists() or "default:t_abc" not in load_state(tmp_path)["tasks"]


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
    assert len([c for c in mcp.comments_for(ot_id) if c.startswith("Profile: donna")]) == 1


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
    add_task(db, "t_abc", body="api_key=supersecretvalue123 use token: abcdefghijklmnop1234567890")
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
    run_sync(tmp_path, mcp, db, cfg_overrides={"complete_on_done": True}, complete_card=completer)
    ot_id = load_state(tmp_path)["tasks"]["default:t_abc"]["ot_id"]
    # Hermes completes the card -> plugin ticks OT done
    set_status(db, "t_abc", "done", result="worker finished")
    run_sync(tmp_path, mcp, db, cfg_overrides={"complete_on_done": True}, complete_card=completer)
    assert mcp.tasks[ot_id]["completed"] is True
    assert len(mcp.tool_calls("complete_tasks")) == 1
    # the OT completion was plugin-driven: reverse sync must not touch the card
    assert completer.calls == []
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert entry["rev_done_reason"] == "hermes_done"
    run_sync(tmp_path, mcp, db, cfg_overrides={"complete_on_done": True}, complete_card=completer)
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
    run_sync(tmp_path, mcp, db, cfg_overrides={"reverse_sync": False}, complete_card=completer)
    ot_id = load_state(tmp_path)["tasks"]["default:t_abc"]["ot_id"]
    mcp.tasks[ot_id]["completed"] = True
    summary = run_sync(tmp_path, mcp, db, cfg_overrides={"reverse_sync": False}, complete_card=completer)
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
    absent = [
        sync.McpError("no such task (unknown, deleted, or not visible to you); nothing was changed",
                      code="not_found", payload={"error": "not_found"}),
        sync.McpError("HTTP 404", code=404),
        sync.McpError("task not found", code="rpc"),
    ]
    for exc in absent:
        assert sync.is_absent_error(exc) is True, exc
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
    run_sync(tmp_path, mcp, db, cfg_overrides={"complete_on_done": True}, complete_card=completer)
    ot_id = load_state(tmp_path)["tasks"]["default:t_abc"]["ot_id"]
    # Mohamed trashes the mirrored OpenTodo task, then the Hermes card completes
    mcp.delete_task(ot_id)
    set_status(db, "t_abc", "done", result="finished")
    summary = run_sync(tmp_path, mcp, db, cfg_overrides={"complete_on_done": True}, complete_card=completer)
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
        summary = run_sync(tmp_path, mcp, db, cfg_overrides={"complete_on_done": True}, complete_card=completer)
        assert summary["pending"] == 0
        assert summary["errors"] == []
        assert summary["gone"] == 0
    assert len(mcp.calls) == calls_before
    assert len(mcp.tool_calls("create_tasks")) == creates_before
    assert (tmp_path / "sync.log").read_text("utf-8").count(f"ot task {ot_id} is gone") == 1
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
    # rate-limit answer likewise keeps pending
    mcp.fail_tools["move_tasks"] = sync.McpError("rate limit exceeded", code="rpc")
    summary = run_sync(tmp_path, mcp, db)
    assert summary["pending"] == 1
    assert not load_state(tmp_path)["tasks"]["default:t_abc"].get("gone")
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
    assert mcp.tool_calls("create_tasks")[-1]["client_request_id"] == "hermes-kanban-default-t_abc-r1"
    assert mcp.section_name(new_ot) == "In progress"
    assert "**alfred**: Still working on it" in mcp.comments_for(new_ot)

