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
        self._seq = 0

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
            return {"tasks": [
                {"id": tid, "section_id": t["section_id"],
                 "untrusted_text": {"title": t["title"]}}
                for tid, t in self.tasks.items()
            ]}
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
            for tid in arguments["ids"]:
                self.tasks[tid]["section_id"] = arguments.get("section_id")
                self.tasks[tid]["project_id"] = arguments.get("project_id")
            return {"changed": len(arguments["ids"]), "results": [{"id": i, "status": "moved"} for i in arguments["ids"]]}
        if name == "complete_tasks":
            for tid in arguments["ids"]:
                self.tasks[tid]["completed"] = True
            return {"changed": len(arguments["ids"]), "results": [{"id": i, "status": "completed"} for i in arguments["ids"]]}
        if name == "add_comment":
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
    }
    cfg.update(overrides)
    return cfg


def run_sync(tmp_path: Path, mcp: FakeMcp, db: Path, *, token: str | None = TOKEN,
             cfg_overrides: dict | None = None, task_id: str | None = None) -> dict:
    cfg = make_cfg(tmp_path, **(cfg_overrides or {}))
    engine = sync.SyncEngine(cfg, client=mcp, db_path=db, state_path=tmp_path / "state.json",
                             token=TOKEN if token is None else token)
    return engine.reconcile(board="default", task_id=task_id)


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
