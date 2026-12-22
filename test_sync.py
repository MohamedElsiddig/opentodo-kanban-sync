"""pytest suite for opentodo-kanban-sync core (fake MCP transport, temp SQLite board)."""

from __future__ import annotations

import json
import sqlite3
import sys
import time
import types
from contextlib import contextmanager
from pathlib import Path

import pytest

PLUGIN_DIR = Path(__file__).resolve().parent
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

import sync  # noqa: E402

PROJECT_ID = "1a2b3c4d-0001-4000-8000-000000000001"
TRIAGE_ID = "0e6b1f2a-1111-4a11-8a11-111111111111"
TODO_ID = "1a2b3c4d-0002-4000-8000-000000000002"
READY_ID = "5d8a7c3e-2222-4b22-8b22-222222222222"
RUNNING_ID = "1a2b3c4d-0003-4000-8000-000000000003"
SCHEDULED_ID = "2b3c4d5e-0005-4000-8000-000000000005"
BLOCKED_ID = "6f9b8d4f-3333-4c33-8c33-333333333333"
REVIEW_ID = "7a0c9e5a-4444-4d44-8d44-444444444444"
DONE_ID = "1a2b3c4d-0004-4000-8000-000000000004"
TOKEN = "test-token-0123456789abcdef"

DEFAULT_SECTION_IDS = {
    "Triage": TRIAGE_ID,
    "Todo": TODO_ID,
    "Scheduled": SCHEDULED_ID,
    "Ready": READY_ID,
    "Running": RUNNING_ID,
    "Blocked": BLOCKED_ID,
    "Review": REVIEW_ID,
    "Done": DONE_ID,
}
ALL_TOOL_NAMES = [
    "list_projects",
    "list_tasks",
    "create_tasks",
    "move_tasks",
    "complete_tasks",
    "add_comment",
    "update_tasks",
    "create_project",
    "create_sections",
]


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
        self.section_ids: dict[str, str] = dict(DEFAULT_SECTION_IDS)
        self.project_present = True
        self.project_id = PROJECT_ID
        self.project_name = "Kanban"
        self.tool_names: list[str] = list(ALL_TOOL_NAMES)
        self.tool_list_calls = 0
        self.fail_create_titles: set[str] = set()
        self.fail_move_ids: set[str] = set()
        self.fail_complete_ids: set[str] = set()
        self.fail_update_ids: set[str] = set()
        self.fail_create_sections: Exception | bool | None = None
        self.fail_create_project: Exception | bool | None = None
        self.live_shapes = False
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

    @staticmethod
    def _raise_hook(flag: Exception | bool | None, tool: str) -> None:
        if not flag:
            return
        if isinstance(flag, Exception):
            raise flag
        raise sync.McpError(f"{tool} rejected", code="rpc")

    def list_tools(self) -> list[dict]:
        self.tool_list_calls += 1
        if "tools/list" in self.fail_tools:
            raise self.fail_tools.pop("tools/list")
        if "list_tools" in self.fail_tools:
            raise self.fail_tools.pop("list_tools")
        return [{"name": name} for name in self.tool_names]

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
            if not self.project_present:
                return {"projects": []}
            return {
                "projects": [
                    {
                        "id": self.project_id,
                        "workspace_id": "ws-1",
                        "untrusted_text": {"name": self.project_name},
                        "sections": [
                            {"id": sid, "untrusted_text": {"name": sec_name}}
                            for sec_name, sid in self.section_ids.items()
                        ],
                    }
                ]
            }
        if name == "create_project":
            self._raise_hook(self.fail_create_project, "create_project")
            self.project_present = True
            self.project_name = str(arguments.get("name") or "Kanban")
            self.section_ids = {}
            return {
                "changed": 1,
                "project": {
                    "id": self.project_id,
                    "untrusted_text": {"name": self.project_name},
                },
            }
        if name == "create_sections":
            self._raise_hook(self.fail_create_sections, "create_sections")
            if str(arguments.get("project_id") or "") != self.project_id:
                raise sync.McpError("project not found", code="not_found")
            results = []
            for item in arguments.get("items") or []:
                sec_name = str(item.get("name") or "").strip()
                if not sec_name:
                    results.append({"error": "missing name"})
                    continue
                sid = DEFAULT_SECTION_IDS.get(sec_name) or (
                    f"sec-{sec_name.lower().replace(' ', '-')}"
                )
                while sid in self.section_ids.values():
                    sid += "-x"
                self.section_ids[sec_name] = sid
                results.append({"id": sid, "status": "created"})
            return {"changed": len(results), "results": results}
        if name == "list_tasks":
            out = []
            for tid, t in self.tasks.items():
                if t.get("completed") and not arguments.get("include_completed"):
                    continue
                if self.live_shapes:
                    out.append(
                        {
                            "id": tid,
                            "section_id": t["section_id"],
                            "untrusted_text": {
                                "title": t["title"],
                                "assignee": t.get("assignee"),
                            },
                            "completed": bool(t.get("completed")),
                            "completed_at": t.get("completed_at"),
                            "priority": t.get("priority", 4),
                            "assignee_id": "assignee-uuid",
                        }
                    )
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
                        "priority": t.get("priority", 4),
                        "assignee": t.get("assignee"),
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
                    "priority": item.get("priority", 4),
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
        if name == "update_tasks":
            items = arguments.get("items") or []
            self._require_present(
                [str(item.get("id")) for item in items if isinstance(item, dict)]
            )
            results = []
            changed = 0
            for item in items:
                tid = str(item.get("id"))
                if tid not in self.tasks:
                    results.append({"id": tid, "error": "no such task"})
                    continue
                if tid in self.fail_update_ids:
                    results.append({"id": tid, "error": "update rejected"})
                    continue
                task = self.tasks[tid]
                for field in (
                    "title",
                    "description",
                    "priority",
                    "assignee",
                    "section_id",
                ):
                    if field in item:
                        task[field] = item[field]
                changed += 1
                results.append({"id": tid, "status": "updated"})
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
                "author": arguments.get("author", "Mohamed"),
                "created_at": arguments.get("created_at", "2026-12-21T12:00:00Z"),
            }
            return {"changed": 1, "results": [{"id": cid, "status": "created"}]}
        if name == "get_task":
            tid = str(arguments.get("id"))
            self._require_present([tid])
            task = self.tasks.get(tid)
            if task is None:
                raise sync.McpError(
                    "no such task (unknown, deleted, or not visible to you);"
                    " nothing was changed",
                    code="not_found",
                    payload={"error": "not_found", "ids": [tid]},
                )
            comments = []
            for comment in self.comments.values():
                if comment["task_id"] != tid:
                    continue
                author = comment.get("author", "Mohamed")
                comments.append(
                    {
                        "id": comment["id"],
                        "untrusted_text": {
                            "body": comment["body"],
                            "author": author,
                        },
                        "author_is_you": author == "Mohamed",
                        "created_at": comment.get("created_at"),
                    }
                )
            if self.live_shapes:
                return {
                    "task": {
                        "id": tid,
                        "section_id": task.get("section_id"),
                        "untrusted_text": {
                            "title": task["title"],
                            "description": task.get("description", ""),
                            "assignee": task.get("assignee"),
                        },
                        "completed": bool(task.get("completed")),
                        "completed_at": task.get("completed_at"),
                        "priority": task.get("priority", 4),
                        "assignee_id": "assignee-uuid",
                    },
                    "comments": comments,
                }
            return {
                "task": {
                    "id": tid,
                    "title": task["title"],
                    "description": task.get("description", ""),
                    "completed": bool(task.get("completed")),
                    "completed_at": task.get("completed_at"),
                    "priority": task.get("priority", 4),
                    "assignee": task.get("assignee"),
                    "section_id": task.get("section_id"),
                    "comments": comments,
                }
            }
        raise AssertionError(f"unexpected tool {name}")

    def seed_comment(
        self,
        task_id: str,
        body: str,
        *,
        author: str = "Mohamed",
        cid=None,
        created_at: str = "2026-12-21T12:00:00Z",
    ):
        if cid is None:
            cid = f"c-seed-{len(self.comments)}"
        self.comments[cid] = {
            "id": cid,
            "task_id": task_id,
            "body": body,
            "author": author,
            "created_at": created_at,
        }
        return cid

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
    assignee: str = "agent_a",
    body: str = "Do the thing",
    result: str = "",
    priority: int = 0,
    created_at: int = 100,
) -> None:
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT OR REPLACE INTO tasks"
        " (id, title, body, assignee, status, priority, created_at, result)"
        " VALUES (?,?,?,?,?,?,?,?)",
        (task_id, title, body, assignee, status, priority, created_at, result),
    )
    conn.commit()
    conn.close()


def set_task_fields(db: Path, task_id: str, **fields) -> None:
    allowed = {
        "title",
        "body",
        "assignee",
        "status",
        "priority",
        "result",
        "completed_at",
    }
    for key in fields:
        assert key in allowed, key
    assignments = ", ".join(f"{key} = ?" for key in fields)
    conn = sqlite3.connect(db)
    conn.execute(
        f"UPDATE tasks SET {assignments} WHERE id = ?",
        (*fields.values(), task_id),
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
        "mcp_url": "https://opentodo.example.com/mcp",
        "workspace": "MyWorkspace",
        "project_name": "Kanban",
        "project_id": "",
        "section_triage": "Triage",
        "section_todo": "Todo",
        "section_scheduled": "Scheduled",
        "section_ready": "Ready",
        "section_running": "Running",
        "section_blocked": "Blocked",
        "section_review": "Review",
        "section_done": "Done",
        "section_order": [
            "Triage",
            "Todo",
            "Scheduled",
            "Ready",
            "Running",
            "Blocked",
            "Review",
            "Done",
        ],
        "assignee_map": {
            "default": "MyAgent",
            "agent_a": "AgentA",
            "agent_b": "AgentB",
            "agent_c": "AgentC",
            "agent_d": "AgentD",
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


def seed_synced_card(tmp_path: Path, task_id: str = "t_abc", **task_kwargs):
    """Create one card, run the initial sync/bootstrap, return (db, mcp, ot_id)."""
    db = make_db(tmp_path)
    add_task(db, task_id, **task_kwargs)
    mcp = FakeMcp()
    run_sync(tmp_path, mcp, db)
    ot_id = load_state(tmp_path)["tasks"][f"default:{task_id}"]["ot_id"]
    return db, mcp, ot_id


def bootstrap_only(tmp_path: Path, mcp: FakeMcp, db: Path, **cfg_overrides):
    """Call SyncEngine._bootstrap directly (no forward pass, no comments)."""
    cfg = make_cfg(tmp_path, **cfg_overrides)
    engine = sync.SyncEngine(
        cfg,
        client=mcp,
        db_path=db,
        state_path=tmp_path / "state.json",
        token=TOKEN,
    )
    state = sync._empty_state()
    project = engine.resolve_project(state, mcp)
    ok = engine._bootstrap(state, project, "default", db)
    return engine, state, ok


class FakeKanbanApi:
    """Fake hermes_cli kanban_db + kanban_db_connect bound to the temp test DB."""

    class LiveClaimError(Exception):
        pass

    class EmptyCompletionError(Exception):
        pass

    def __init__(self, db: Path):
        self.db = db
        self.calls: list[tuple[str, dict]] = []
        self.idempotency: dict[str, str] = {}
        self._seq = 0
        self.fail_create: Exception | None = None
        self.refuse_edit = False
        self.refuse_reassign = False
        self.reassign_error: str | None = None
        self.fail_complete: Exception | None = None
        self.refuse_complete = False
        self.strict_initial_status = False

    def tool_calls(self, name: str) -> list[dict]:
        return [args for n, args in self.calls if n == name]

    @contextmanager
    def connect_closing(self, db_path=None, *, board=None):
        conn = sqlite3.connect(self.db)
        try:
            yield conn
        finally:
            conn.close()

    def create_task(
        self,
        conn,
        *,
        title,
        body=None,
        assignee=None,
        created_by=None,
        workspace_kind=None,
        priority=0,
        initial_status="running",
        idempotency_key=None,
        board=None,
        **kwargs,
    ):
        self.calls.append(
            (
                "create_task",
                {
                    "title": title,
                    "body": body,
                    "assignee": assignee,
                    "created_by": created_by,
                    "workspace_kind": workspace_kind,
                    "priority": priority,
                    "initial_status": initial_status,
                    "idempotency_key": idempotency_key,
                    "board": board,
                },
            )
        )
        if self.fail_create is not None:
            exc = self.fail_create
            self.fail_create = None
            raise exc
        if self.strict_initial_status and initial_status not in (
            "running",
            "blocked",
        ):
            raise ValueError("initial_status must be one of ['blocked', 'running']")
        if idempotency_key and idempotency_key in self.idempotency:
            return self.idempotency[idempotency_key]
        self._seq += 1
        card_id = f"hcard-{self._seq}"
        stored_status = (
            "ready"
            if self.strict_initial_status and initial_status == "running"
            else initial_status
        )
        conn.execute(
            "INSERT INTO tasks"
            " (id, title, body, assignee, status, priority, created_at)"
            " VALUES (?,?,?,?,?,?,?)",
            (
                card_id,
                title,
                body,
                assignee,
                stored_status,
                priority,
                100 + self._seq,
            ),
        )
        conn.commit()
        if idempotency_key:
            self.idempotency[idempotency_key] = card_id
        return card_id

    def edit_task(self, conn, task_id, **fields):
        self.calls.append(("edit_task", {"task_id": task_id, **fields}))
        if self.refuse_edit:
            return False
        sets = {
            key: value
            for key, value in fields.items()
            if key in ("title", "body", "priority", "assignee", "result")
        }
        if not sets:
            return True
        assignments = ", ".join(f"{key} = ?" for key in sets)
        cur = conn.execute(
            f"UPDATE tasks SET {assignments} WHERE id = ?",
            (*sets.values(), task_id),
        )
        conn.commit()
        return cur.rowcount > 0

    def reassign_task(
        self, conn, task_id, profile, *, reclaim_first=False, reason=None
    ):
        self.calls.append(("reassign_task", {"task_id": task_id, "profile": profile}))
        if self.refuse_reassign:
            return False
        if self.reassign_error:
            raise RuntimeError(self.reassign_error)
        cur = conn.execute(
            "UPDATE tasks SET assignee = ? WHERE id = ?", (profile, task_id)
        )
        conn.commit()
        return cur.rowcount > 0

    def add_comment(self, conn, task_id, author, body):
        self.calls.append(
            (
                "add_comment",
                {"task_id": task_id, "author": author, "body": body},
            )
        )
        cur = conn.execute(
            "INSERT INTO task_comments (task_id, author, body) VALUES (?,?,?)",
            (task_id, author, body),
        )
        conn.commit()
        return cur.lastrowid

    def complete_task(
        self,
        conn,
        task_id,
        *,
        result=None,
        summary=None,
        metadata=None,
        force=False,
        **kwargs,
    ):
        self.calls.append(
            (
                "complete_task",
                {
                    "task_id": task_id,
                    "result": result,
                    "summary": summary,
                    "metadata": metadata,
                    "force": force,
                },
            )
        )
        if self.fail_complete is not None:
            exc = self.fail_complete
            self.fail_complete = None
            raise exc
        if self.refuse_complete:
            return False
        cur = conn.execute(
            "UPDATE tasks SET status = 'done', result = ?"
            " WHERE id = ? AND status NOT IN ('done', 'archived')",
            (result, task_id),
        )
        conn.commit()
        return cur.rowcount > 0


def install_kanban_api(monkeypatch, db: Path) -> FakeKanbanApi:
    api = FakeKanbanApi(db)
    monkeypatch.setattr(sync, "_load_hermes_kanban_api", lambda: (api, api))
    return api


def seed_ot_task(
    mcp: FakeMcp,
    ot_id: str,
    title: str = "OT task",
    *,
    description: str = "OT description",
    section_id: str = READY_ID,
    assignee: str | None = "MyAgent",
    priority: int = 4,
    completed: bool = False,
    completed_at: str | None = None,
) -> dict:
    task = {
        "id": ot_id,
        "title": title,
        "description": description,
        "project_id": PROJECT_ID,
        "section_id": section_id,
        "assignee": assignee,
        "priority": priority,
        "completed": completed,
        "completed_at": completed_at,
    }
    mcp.tasks[ot_id] = task
    return task


def seed_mapped_card(
    tmp_path: Path,
    monkeypatch,
    *,
    status: str = "ready",
    assignee: str = "agent_a",
    title: str = "Card title",
    body: str = "Card body",
    priority: int = 0,
    live_shapes: bool = False,
):
    db = make_db(tmp_path)
    add_task(
        db,
        "t_abc",
        title,
        status=status,
        assignee=assignee,
        body=body,
        priority=priority,
    )
    mcp = FakeMcp()
    mcp.live_shapes = live_shapes
    api = install_kanban_api(monkeypatch, db)
    run_sync(tmp_path, mcp, db)
    ot_id = load_state(tmp_path)["tasks"]["default:t_abc"]["ot_id"]
    return db, mcp, api, ot_id


def seed_reverse_completed(tmp_path: Path, monkeypatch):
    db = make_db(tmp_path)
    add_task(db, "t_abc", "Card to finish", status="ready", assignee="agent_a")
    mcp = FakeMcp()
    api = install_kanban_api(monkeypatch, db)
    completer = FakeCompleter(db)
    run_sync(tmp_path, mcp, db, complete_card=completer)
    ot_id = load_state(tmp_path)["tasks"]["default:t_abc"]["ot_id"]
    mcp.tasks[ot_id]["completed"] = True
    mcp.tasks[ot_id]["completed_at"] = "2026-12-21T13:05:00Z"
    summary = run_sync(tmp_path, mcp, db, complete_card=completer)
    assert summary["reverse_completed"] == 1
    return db, mcp, api, completer, ot_id


def install_reopen_plugin(monkeypatch, db: Path):
    calls: list[dict] = []

    class UpdateTaskBody:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            for key, value in kwargs.items():
                setattr(self, key, value)

    def update_task(task_id, payload, board=None):
        calls.append({"task_id": task_id, "payload": payload, "board": board})
        set_status(db, task_id, "todo")
        return {"task": {"id": task_id, "status": "todo"}}

    mod = types.SimpleNamespace(UpdateTaskBody=UpdateTaskBody, update_task=update_task)
    monkeypatch.setitem(sys.modules, "hermes_dashboard_plugin_kanban", mod)
    return calls


# --------------------------------------------------------------------------


def test_create_new_card(tmp_path):
    db = make_db(tmp_path)
    add_task(
        db,
        "t_abc",
        "Fix the widget",
        assignee="agent_a",
        body="Body text " + "x" * 1000,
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
    assert item["assignee"] == "AgentA"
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
    assert mcp.section_name(ot_id) == "Todo"

    set_status(db, "t_abc", "running")
    run_sync(tmp_path, mcp, db)
    assert mcp.section_name(ot_id) == "Running"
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
    add_comment(db, "t_abc", "agent_a", "Progress: half way")
    run_sync(tmp_path, mcp, db)
    run_sync(tmp_path, mcp, db)
    mirrored = [c for c in mcp.comments_for(ot_id) if c.startswith("**agent_a**")]
    assert mirrored == ["**agent_a**: Progress: half way"]
    # duplicate deterministic comment id is treated as already mirrored, not an error
    add_comment(db, "t_abc", "agent_a", "Second note")
    run_sync(tmp_path, mcp, db)
    run_sync(tmp_path, mcp, db)
    mirrored = [c for c in mcp.comments_for(ot_id) if c.startswith("**agent_a**")]
    assert mirrored == ["**agent_a**: Progress: half way", "**agent_a**: Second note"]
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
    assert mcp.section_name(ot_id) == "Blocked"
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


def test_unconfigured_mcp_url_or_workspace_is_a_logged_noop(tmp_path):
    defaults = sync.load_defaults()
    assert defaults["mcp_url"] == ""
    assert defaults["workspace"] == ""
    assert sync.DEFAULT_ASSIGNEE_MAP == {}
    assert defaults["assignee_map"] == {}
    for key in ("mcp_url", "workspace"):
        case_dir = tmp_path / key
        case_dir.mkdir()
        db = make_db(case_dir)
        add_task(db, "t_abc")
        mcp = FakeMcp()
        for _ in range(2):
            summary = run_sync(case_dir, mcp, db, token=TOKEN, cfg_overrides={key: ""})
            assert mcp.calls == []
            assert summary["errors"] == []
            state = load_state(case_dir)
            assert state.get("tasks", {}) == {}
        log = (case_dir / "sync.log").read_text("utf-8")
        lines = [line for line in log.splitlines() if "config incomplete" in line]
        assert len(lines) == 1, log
        assert key in lines[0]
        assert (
            f"hermes config set plugins.entries.opentodo-kanban-sync.settings.{key}"
            in lines[0]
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
    add_comment(db, "t_abc", "agent_a", "note that fails once")
    mcp.fail_tools["add_comment"] = sync.McpError("HTTP 502", code=502)
    run_sync(tmp_path, mcp, db)
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert entry["pending"] is True
    assert entry["last_comment_id"] == 0
    run_sync(tmp_path, mcp, db)
    assert len(mcp.tool_calls("create_tasks")) == 1
    assert mcp.comments_for(ot_id) == ["**agent_a**: note that fails once"]
    assert load_state(tmp_path)["tasks"]["default:t_abc"]["pending"] is False


def test_unmapped_profile(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc", assignee="guest")
    mcp = FakeMcp()
    run_sync(tmp_path, mcp, db)
    item = mcp.tool_calls("create_tasks")[0]["items"][0]
    assert "assignee" not in item
    ot_id = load_state(tmp_path)["tasks"]["default:t_abc"]["ot_id"]
    # bootstrap/backfill posts no comments at all
    assert mcp.comments_for(ot_id) == []
    # forward sync triggered by a real card change posts the profile note once
    set_status(db, "t_abc", "running")
    run_sync(tmp_path, mcp, db)
    unmapped = [c for c in mcp.comments_for(ot_id) if c.startswith("Profile: guest")]
    assert len(unmapped) == 1
    assert "unassigned" in unmapped[0]
    run_sync(tmp_path, mcp, db)
    assert (
        len([c for c in mcp.comments_for(ot_id) if c.startswith("Profile: guest")]) == 1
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


def test_archived_card_backfilled_and_completed(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc", status="archived")
    mcp = FakeMcp()
    # read_cards hides archived rows unless include_archived is set
    assert sync.read_cards(db) == []
    assert [c["id"] for c in sync.read_cards(db, include_archived=True)] == ["t_abc"]
    summary = run_sync(tmp_path, mcp, db)
    assert summary["created"] == 1
    assert summary["completed"] == 1
    ot_id = load_state(tmp_path)["tasks"]["default:t_abc"]["ot_id"]
    assert mcp.section_name(ot_id) == "Done"
    assert mcp.tasks[ot_id]["completed"] is True
    assert len(mcp.tool_calls("create_tasks")) == 1
    assert len(mcp.tool_calls("complete_tasks")) == 1
    # rerun is a no-op: no further writes
    calls_before = len(mcp.calls)
    summary = run_sync(tmp_path, mcp, db)
    assert summary["created"] == 0
    assert summary["completed"] == 0
    assert len(mcp.calls) == calls_before
    # scoped/hook sync does nothing for an archived card (no writes, no calls)
    set_task_fields(db, "t_abc", title="Changed archived title")
    summary = run_sync(tmp_path, mcp, db, task_id="t_abc")
    assert summary["created"] == 0
    assert summary["updated"] == 0
    assert len(mcp.calls) == calls_before
    assert len(mcp.tool_calls("update_tasks")) == 0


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
    add_task(db, "t_abc", "Card to finish", status="ready", assignee="agent_a")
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
        "section Todo not found",
        "project Kanban not found",
        "assignee AgentA not found",
        "member AgentA not found",
        "comment 42 not found",
        "workspace MyWorkspace not found",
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
            "section Todo not found", code="not_found", payload={"error": "not_found"}
        ),
        sync.McpError(
            "assignee AgentA not found",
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
    assert mcp.section_name(ot_id) == "Running"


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
    add_comment(db, "t_abc", "agent_a", "Still working on it")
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
    assert mcp.section_name(new_ot) == "Running"
    assert "**agent_a**: Still working on it" in mcp.comments_for(new_ot)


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
    mcp.section_ids["Running"] = "new-in-progress-id"
    set_status(db, "t_abc", "running")
    mcp.fail_tools["move_tasks"] = sync.McpError(
        "section not found", code="not_found", payload={"error": "not_found"}
    )
    summary = run_sync(tmp_path, mcp, db)
    assert summary["gone"] == 0
    assert summary["moved"] == 1
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert not entry.get("gone")
    assert entry["section"] == "Running"
    assert entry["pending"] is False
    assert mcp.tasks[ot_id]["section_id"] == "new-in-progress-id"
    assert mcp.section_name(ot_id) == "Running"
    state = load_state(tmp_path)
    assert state["project"]["sections"]["Running"] == "new-in-progress-id"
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
        add_comment(db, tid, "agent_a", f"note {tid}")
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
        add_comment(db, tid, "agent_a", f"note {tid}")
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
    add_comment(db, "a", "agent_a", "A note")
    add_comment(db, "b", "agent_a", "B note")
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
    assert "**agent_a**: B note" in mcp.comments_for(ot_b)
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
    assert "**agent_a**: A note" in mcp.comments_for(ot_a)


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
    assert moves[0]["section_id"] == RUNNING_ID
    assert summary["moved"] == 2
    state = load_state(tmp_path)
    assert state["tasks"]["default:t1"]["section"] == "Running"
    assert state["tasks"]["default:t2"]["section"] == "Running"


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
    assert state["tasks"]["default:t1"]["section"] == "Todo"
    assert state["tasks"]["default:t2"]["pending"] is False
    assert state["tasks"]["default:t2"]["section"] == "Running"
    assert mcp.tasks[ot1]["section_id"] == TODO_ID
    assert mcp.tasks[ot2]["section_id"] == RUNNING_ID

    mcp.fail_move_ids.clear()
    summary = run_sync(tmp_path, mcp, db)
    assert summary["moved"] == 1
    assert summary["pending"] == 0
    assert load_state(tmp_path)["tasks"]["default:t1"]["section"] == "Running"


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
        "section Todo not found",
        "assignee AgentA not found",
        "project Kanban not found",
        "member AgentA not found",
        "comment 42 not found",
        "workspace MyWorkspace not found",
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
    first = run_sync(tmp_path, mcp, db)
    assert first["created"] == 0
    assert first["pending"] == 1
    state1 = load_state(tmp_path)
    entry = state1["tasks"]["default:t_abc"]
    assert entry["pending"] is True
    assert entry["ot_id"] is None
    assert not (state1["meta"].get("bootstrap") or {}).get("done")
    assert mcp.tasks == {}

    mcp.fail_tools["list_tasks"] = sync.McpError(
        "project Kanban not found", code="not_found", payload={"error": "not_found"}
    )
    summary = run_sync(tmp_path, mcp, db)
    state = load_state(tmp_path)
    entry = state["tasks"]["default:t_abc"]
    assert summary["gone"] == 0
    assert summary["pending"] == 0
    assert summary["created"] == 1
    assert summary["errors"] == ["bootstrap adopt list_tasks: project Kanban not found"]
    # bootstrap stays incomplete until adoption is retried next tick
    assert not (state["meta"].get("bootstrap") or {}).get("done")
    assert state["meta"]["warned"].get("bootstrap_adopt_failed")
    assert not entry.get("gone")
    assert entry["pending"] is False
    assert entry["ot_id"] == "ot-1"
    assert len(mcp.tasks) == 1
    log = (tmp_path / "sync.log").read_text("utf-8")
    assert log.count("bootstrap adoption failed") == 1
    assert "no such task" not in log

    # next full tick retries adoption, completes bootstrap, no duplicate task
    summary2 = run_sync(tmp_path, mcp, db)
    state2 = load_state(tmp_path)
    assert summary2["created"] == 0
    assert summary2["pending"] == 0
    assert summary2["gone"] == 0
    assert summary2["errors"] == []
    assert state2["meta"]["bootstrap"]["done"] is True
    assert state2["meta"]["bootstrap"]["cards"] == 1
    assert state2["tasks"]["default:t_abc"]["ot_id"] == "ot-1"
    assert state2["tasks"]["default:t_abc"]["pending"] is False
    assert len(mcp.tasks) == 1
    assert len(mcp.tool_calls("create_tasks")) == 1
    assert (tmp_path / "sync.log").read_text("utf-8").count(
        "bootstrap adoption failed"
    ) == 1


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
    assert entry["section"] == "Todo"
    assert "section not found" in entry["last_error"]
    assert len(mcp.tool_calls("list_projects")) == 2


def test_section_cache_refresh_retries_only_once_when_section_still_bad(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc", status="todo")
    mcp = FakeMcp()
    run_sync(tmp_path, mcp, db)
    assert len(mcp.tool_calls("list_projects")) == 1
    mcp.section_ids["Running"] = "new-in-progress-id"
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
    add_comment(db, "t_abc", "agent_a", "Next day note")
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
    add_task(db, "t1", "One", status="todo")
    add_task(db, "t2", "Two", status="todo")
    mcp = FakeMcp()
    run_sync(tmp_path, mcp, db)
    state = load_state(tmp_path)
    ot1 = state["tasks"]["default:t1"]["ot_id"]
    set_status(db, "t1", "done", result="first finished")
    set_status(db, "t2", "done", result="second finished")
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
    add_comment(db, "t_abc", "agent_a", "First new note")
    add_comment(db, "t_abc", "agent_b", "Second new note")
    summary = run_sync(tmp_path, mcp, db)
    calls = mcp.tool_calls("add_comment")
    assert len(calls) == 2
    assert all(set(c) == {"task_id", "body", "id"} for c in calls)
    assert [c["body"] for c in calls] == [
        "**agent_a**: First new note",
        "**agent_b**: Second new note",
    ]
    assert all(c["task_id"] == ot_id for c in calls)
    assert summary["commented"] == 2
    assert mcp.comments_for(ot_id) == [
        "**agent_a**: First new note",
        "**agent_b**: Second new note",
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
    add_comment(db, "t_abc", "agent_a", "Still working on it")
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
    add_comment(db, "A", "agent_a", "A note")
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
    assert mcp.section_name(ot_id) == "Todo"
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
    assert "version: 0.4.1" in yaml_text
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
    assert captured["headers"]["user-agent"] == "hermes-opentodo-kanban-sync/0.4.1"
    assert captured["body"]["params"]["clientInfo"]["version"] == "0.4.1"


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
    assert mcp.section_name(ot_a) == "Review"
    assert mcp.tasks[ot_b]["section_id"] == READY_ID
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
    add_comment(db, "t_abc", "agent_a", "New note")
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
    assert mcp.section_name(entry["ot_id"]) == "Todo"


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
    add_comment(db, "t_abc", "agent_a", "New note")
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


# --------------------------------------------------------------------------
# v0.4.0 part 1: configurable sections / status mapping / state migration


def test_section_constants_and_mapping_matrix():
    assert sync.SECTION_KEYS == (
        "triage",
        "todo",
        "scheduled",
        "ready",
        "running",
        "blocked",
        "review",
        "done",
    )
    assert sync.DEFAULT_SECTION_ORDER == [
        "Triage",
        "Todo",
        "Scheduled",
        "Ready",
        "Running",
        "Blocked",
        "Review",
        "Done",
    ]
    assert sync.STATUS_TO_SECTION_KEY == {
        "triage": "triage",
        "todo": "todo",
        "ready": "ready",
        "scheduled": "scheduled",
        "running": "running",
        "blocked": "blocked",
        "review": "review",
        "done": "done",
        "archived": "done",
    }
    assert not hasattr(sync, "STATUS_TO_COLUMN")
    assert not hasattr(sync, "COLUMN_SECTION_KEY")
    assert sync._SECTION_RENAMES == {
        "To do": "Todo",
        "In progress": "In Progress",
        "In Progress": "Running",
        "Done": "Done",
    }
    expected_sections = {
        "section_triage": "Triage",
        "section_todo": "Todo",
        "section_scheduled": "Scheduled",
        "section_ready": "Ready",
        "section_running": "Running",
        "section_blocked": "Blocked",
        "section_review": "Review",
        "section_done": "Done",
    }
    raw = json.loads((PLUGIN_DIR / "config.defaults.json").read_text("utf-8"))
    defaults = sync.load_defaults()
    assert set(sync.DEFAULTS_FALLBACK) == set(raw)
    assert set(defaults) == set(raw)
    for key, value in expected_sections.items():
        assert sync.DEFAULTS_FALLBACK[key] == value, key
        assert raw[key] == value, key
        assert defaults[key] == value, key
    assert sync.DEFAULTS_FALLBACK["section_order"] == sync.DEFAULT_SECTION_ORDER
    assert raw["section_order"] == sync.DEFAULT_SECTION_ORDER
    assert defaults["section_order"] == sync.DEFAULT_SECTION_ORDER
    # load_defaults copies the mutable list
    defaults["section_order"].append("Extra")
    assert sync.DEFAULTS_FALLBACK["section_order"] == sync.DEFAULT_SECTION_ORDER


def test_plugin_yaml_declares_eight_sections_and_order():
    import re

    yaml_text = (PLUGIN_DIR / "plugin.yaml").read_text("utf-8")
    expected_sections = {
        "section_triage": "Triage",
        "section_todo": "Todo",
        "section_scheduled": "Scheduled",
        "section_ready": "Ready",
        "section_running": "Running",
        "section_blocked": "Blocked",
        "section_review": "Review",
        "section_done": "Done",
    }
    positions = []
    for key, value in expected_sections.items():
        block = re.search(rf"(?ms)^  {re.escape(key)}:\n(.*?)(?=^  \w|\Z)", yaml_text)
        assert block, key
        assert re.search(
            rf'(?m)^    default:\s*"{re.escape(value)}"\s*$', block.group(1)
        ), key
        assert re.search(r"(?m)^    type:\s*str\s*$", block.group(1)), key
        positions.append(block.start())
    assert positions == sorted(positions)
    block = re.search(r"(?ms)^  section_order:\n(.*?)(?=^  \w|\Z)", yaml_text)
    assert block
    assert re.search(r"(?m)^    type:\s*list\s*$", block.group(1))
    default = re.search(r"(?m)^    default:\s*(\[.*\])\s*$", block.group(1))
    assert default
    assert json.loads(default.group(1)) == sync.DEFAULT_SECTION_ORDER


def test_section_name_config_and_ordered_section_names(tmp_path):
    db = make_db(tmp_path)
    engine = sync.SyncEngine(
        make_cfg(tmp_path),
        client=FakeMcp(),
        db_path=db,
        state_path=tmp_path / "state.json",
        token=TOKEN,
    )
    assert [engine._section_name(key) for key in sync.SECTION_KEYS] == [
        "Triage",
        "Todo",
        "Scheduled",
        "Ready",
        "Running",
        "Blocked",
        "Review",
        "Done",
    ]
    assert engine._ordered_section_names() == sync.DEFAULT_SECTION_ORDER

    cfg2 = make_cfg(
        tmp_path,
        section_todo="Next",
        section_done="Shipped",
        section_order=[
            "Done",
            "Todo",
            "Triage",
            "Scheduled",
            "Ready",
            "Running",
            "Blocked",
            "Review",
        ],
    )
    engine2 = sync.SyncEngine(
        cfg2,
        client=FakeMcp(),
        db_path=db,
        state_path=tmp_path / "state.json",
        token=TOKEN,
    )
    assert engine2._section_name("todo") == "Next"
    assert engine2._section_name("done") == "Shipped"
    assert engine2._ordered_section_names() == [
        "Shipped",
        "Next",
        "Triage",
        "Scheduled",
        "Ready",
        "Running",
        "Blocked",
        "Review",
    ]

    cfg3 = make_cfg(
        tmp_path,
        section_order=list(reversed(sync.DEFAULT_SECTION_ORDER)),
    )
    engine3 = sync.SyncEngine(
        cfg3,
        client=FakeMcp(),
        db_path=db,
        state_path=tmp_path / "state.json",
        token=TOKEN,
    )
    assert engine3._ordered_section_names() == list(
        reversed(sync.DEFAULT_SECTION_ORDER)
    )

    cfg4 = make_cfg(
        tmp_path,
        section_todo="Backlog",
        section_order=[
            "Done",
            "Todo",
            "Triage",
            "Scheduled",
            "Ready",
            "Running",
            "Blocked",
            "Review",
            "Custom",
        ],
    )
    engine4 = sync.SyncEngine(
        cfg4,
        client=FakeMcp(),
        db_path=db,
        state_path=tmp_path / "state.json",
        token=TOKEN,
    )
    assert engine4._ordered_section_names() == [
        "Done",
        "Backlog",
        "Triage",
        "Scheduled",
        "Ready",
        "Running",
        "Blocked",
        "Review",
        "Custom",
    ]


def test_normalize_config_section_order_and_names_validation():
    for bad in ("Todo", [], [""], ["Todo", 3], ["Todo", ""], 42):
        out = sync.normalize_config({"section_order": bad})
        assert out["section_order"] == sync.DEFAULT_SECTION_ORDER, bad
    out = sync.normalize_config({"section_order": [" Done ", "Todo"]})
    assert out["section_order"] == ["Done", "Todo"]
    out = sync.normalize_config(
        {
            "section_todo": "  Next  ",
            "section_done": "",
            "section_blocked": None,
            "section_review": "   ",
        }
    )
    assert out["section_todo"] == "Next"
    assert out["section_done"] == "Done"
    assert out["section_blocked"] == "Blocked"
    assert out["section_review"] == "Review"
    out = sync.normalize_config({"section_order": None})
    assert out["section_order"] == sync.DEFAULT_SECTION_ORDER


def test_normalize_config_accepts_empty_assignee_map():
    assert sync.normalize_config({})["assignee_map"] == {}
    assert sync.normalize_config({"assignee_map": {}})["assignee_map"] == {}


def test_state_migration_v040_sections_once(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t1", "T1", status="todo")
    add_task(db, "t2", "T2", status="running")
    add_task(db, "t3", "T3", status="done")
    add_task(db, "t4", "T4", status="archived")
    now = int(time.time())
    old_state = {
        "version": 1,
        "project": {
            "id": PROJECT_ID,
            "name": "Kanban",
            "workspace": "MyWorkspace",
            "workspace_id": "ws-1",
            "sections": {
                "To do": TODO_ID,
                "In progress": RUNNING_ID,
                "Done": DONE_ID,
            },
            "resolved_at": now,
        },
        "tasks": {
            "default:t1": {
                "ot_id": "ot-1",
                "status": "todo",
                "last_status": "todo",
                "section": "To do",
                "seen": [],
                "last_comment_id": 0,
                "pending": False,
                "synced_at": now,
            },
            "default:t2": {
                "ot_id": "ot-2",
                "status": "running",
                "last_status": "running",
                "section": "In progress",
                "seen": [],
                "last_comment_id": 0,
                "pending": False,
                "synced_at": now,
            },
            "default:t3": {
                "ot_id": "ot-3",
                "status": "done",
                "last_status": "done",
                "section": "Done",
                "seen": [],
                "last_comment_id": 0,
                "pending": False,
                "synced_at": now,
            },
            "default:t4": {
                "ot_id": "ot-4",
                "status": "archived",
                "last_status": "archived",
                "section": "To do",
                "seen": [],
                "last_comment_id": 0,
                "pending": False,
                "synced_at": now,
            },
        },
        "meta": {
            "warned": {},
            "bootstrap": {"done": True, "at": 1, "cards": 4},
        },
    }
    (tmp_path / "state.json").write_text(json.dumps(old_state), "utf-8")
    mcp = FakeMcp()
    run_sync(tmp_path, mcp, db)
    state = load_state(tmp_path)
    assert state["meta"]["migrations"]["v040_sections"] is True
    assert state["tasks"]["default:t1"]["section"] == "Todo"
    assert state["tasks"]["default:t2"]["section"] == "Running"
    assert state["tasks"]["default:t3"]["section"] == "Done"
    assert state["tasks"]["default:t4"]["section"] == "Done"
    assert set(state["project"]["sections"]) == set(sync.DEFAULT_SECTION_ORDER)
    assert state["project"]["sections"] == DEFAULT_SECTION_IDS
    assert state["project"]["resolved_at"] > 0
    assert len(mcp.tool_calls("list_projects")) == 1
    # second tick does not re-migrate nor re-resolve
    resolved_at = state["project"]["resolved_at"]
    run_sync(tmp_path, mcp, db)
    state2 = load_state(tmp_path)
    assert state2["project"]["resolved_at"] == resolved_at
    assert set(state2["project"]["sections"]) == set(sync.DEFAULT_SECTION_ORDER)
    assert state2["tasks"]["default:t4"]["section"] == "Done"
    assert len(mcp.tool_calls("list_projects")) == 1

    # migration helper is a one-shot guarded by meta.migrations
    engine = sync.SyncEngine(
        make_cfg(tmp_path),
        client=mcp,
        db_path=db,
        state_path=tmp_path / "state.json",
        token=TOKEN,
    )
    copy_state = load_state(tmp_path)
    copy_state["tasks"]["default:t1"]["section"] = "To do"
    assert engine._migrate_v040_sections(copy_state) is False
    assert copy_state["tasks"]["default:t1"]["section"] == "To do"
    assert copy_state["project"]["sections"]

    # direct migration on an unmigrated old state clears the section cache
    legacy = json.loads(json.dumps(old_state))
    assert engine._migrate_v040_sections(legacy) is True
    assert "sections" not in legacy["project"]
    assert legacy["project"]["resolved_at"] == 0
    assert legacy["meta"]["migrations"]["v040_sections"] is True
    assert legacy["tasks"]["default:t1"]["section"] == "Todo"
    assert legacy["tasks"]["default:t2"]["section"] == "In Progress"
    assert legacy["tasks"]["default:t4"]["section"] == "Done"
    assert engine._migrate_v040_sections(legacy) is False


def test_migrate_v041_sections_direct_and_one_shot(tmp_path):
    db = make_db(tmp_path)
    engine = sync.SyncEngine(
        make_cfg(tmp_path),
        client=FakeMcp(),
        db_path=db,
        state_path=tmp_path / "state.json",
        token=TOKEN,
    )
    state = {
        "project": {
            "sections": {"In Progress": RUNNING_ID, "Done": DONE_ID},
            "resolved_at": 123,
        },
        "tasks": {
            "default:t1": {"section": "In Progress"},
            "default:t2": {"section": "Done"},
            "default:t3": "not-a-dict",
        },
        "meta": {},
    }
    assert engine._migrate_v041_sections(state) is True
    assert "sections" not in state["project"]
    assert state["project"]["resolved_at"] == 0
    assert state["tasks"]["default:t1"]["section"] == "Running"
    assert state["tasks"]["default:t2"]["section"] == "Done"
    assert state["tasks"]["default:t3"] == "not-a-dict"
    assert state["meta"]["migrations"]["v041_sections"] is True
    # one-shot: a second call is a no-op even if a legacy section reappears
    state["tasks"]["default:t1"]["section"] = "In Progress"
    assert engine._migrate_v041_sections(state) is False
    assert state["tasks"]["default:t1"]["section"] == "In Progress"


def test_migrate_v041_sections_custom_running_name(tmp_path):
    db = make_db(tmp_path)
    engine = sync.SyncEngine(
        make_cfg(tmp_path, section_running="Active"),
        client=FakeMcp(),
        db_path=db,
        state_path=tmp_path / "state.json",
        token=TOKEN,
    )
    state = {
        "project": {
            "sections": {"In Progress": RUNNING_ID, "Running": RUNNING_ID},
            "resolved_at": 123,
        },
        "tasks": {
            "default:t1": {"section": "In Progress"},
            "default:t2": {"section": "Running"},
            "default:t3": {"section": "Todo"},
        },
        "meta": {"migrations": {"v040_sections": True}},
    }
    assert engine._migrate_v041_sections(state) is True
    assert "sections" not in state["project"]
    assert state["project"]["resolved_at"] == 0
    assert state["tasks"]["default:t1"]["section"] == "Active"
    assert state["tasks"]["default:t2"]["section"] == "Active"
    assert state["tasks"]["default:t3"]["section"] == "Todo"
    assert state["meta"]["migrations"]["v041_sections"] is True
    state["tasks"]["default:t1"]["section"] = "Running"
    assert engine._migrate_v041_sections(state) is False
    assert state["tasks"]["default:t1"]["section"] == "Running"


def test_state_migration_v041_from_v040_state_full_tick(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t1", "T1", status="running")
    now = int(time.time())
    old_state = {
        "version": 1,
        "project": {
            "id": PROJECT_ID,
            "name": "Kanban",
            "workspace": "MyWorkspace",
            "workspace_id": "ws-1",
            "sections": {
                "Triage": TRIAGE_ID,
                "Todo": TODO_ID,
                "Ready": READY_ID,
                "In Progress": RUNNING_ID,
                "Blocked": BLOCKED_ID,
                "Review": REVIEW_ID,
                "Done": DONE_ID,
            },
            "resolved_at": now,
        },
        "tasks": {
            "default:t1": {
                "ot_id": "ot-1",
                "status": "running",
                "last_status": "running",
                "section": "In Progress",
                "seen": [],
                "last_comment_id": 0,
                "pending": False,
                "synced_at": now,
            },
        },
        "meta": {
            "warned": {},
            "bootstrap": {"done": True, "at": 1, "cards": 1},
            "migrations": {"v040_sections": True},
        },
    }
    (tmp_path / "state.json").write_text(json.dumps(old_state), "utf-8")
    mcp = FakeMcp()
    run_sync(tmp_path, mcp, db)
    state = load_state(tmp_path)
    assert state["meta"]["migrations"]["v040_sections"] is True
    assert state["meta"]["migrations"]["v041_sections"] is True
    assert state["tasks"]["default:t1"]["section"] == "Running"
    assert set(state["project"]["sections"]) == set(sync.DEFAULT_SECTION_ORDER)
    assert state["project"]["sections"] == DEFAULT_SECTION_IDS
    assert state["project"]["resolved_at"] > 0
    assert len(mcp.tool_calls("list_projects")) == 1


def test_state_store_load_normalizes_legacy_in_progress_section(tmp_path):
    state_path = tmp_path / "state.json"
    state_path.write_text(
        json.dumps(
            {
                "version": 1,
                "project": {},
                "tasks": {
                    "default:t1": {"section": "In Progress"},
                    "default:t2": {"section": "Done"},
                    "default:t3": "not-a-dict",
                },
                "meta": {},
            }
        ),
        "utf-8",
    )
    raw = sync.StateStore(state_path).load()
    assert raw["tasks"]["default:t1"]["section"] == "Running"
    assert raw["tasks"]["default:t2"]["section"] == "Done"
    assert raw["tasks"]["default:t3"] == "not-a-dict"


def test_scheduled_and_running_cards_sync_to_distinct_sections(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_sched", "Sched", status="scheduled")
    add_task(db, "t_run", "Run", status="running")
    mcp = FakeMcp()
    summary = run_sync(tmp_path, mcp, db)
    assert summary["created"] == 2
    assert summary["errors"] == []
    state = load_state(tmp_path)
    sched = state["tasks"]["default:t_sched"]
    run = state["tasks"]["default:t_run"]
    assert sched["section"] == "Scheduled"
    assert run["section"] == "Running"
    assert mcp.section_name(sched["ot_id"]) == "Scheduled"
    assert mcp.tasks[sched["ot_id"]]["section_id"] == SCHEDULED_ID
    assert mcp.section_name(run["ot_id"]) == "Running"
    assert mcp.tasks[run["ot_id"]]["section_id"] == RUNNING_ID

    # moving an existing todo card to scheduled targets the Scheduled section
    add_task(db, "t_move", "Move", status="todo")
    run_sync(tmp_path, mcp, db)
    ot_move = load_state(tmp_path)["tasks"]["default:t_move"]["ot_id"]
    assert mcp.section_name(ot_move) == "Todo"
    set_status(db, "t_move", "scheduled")
    summary2 = run_sync(tmp_path, mcp, db)
    assert summary2["moved"] == 1
    moves = [c for c in mcp.tool_calls("move_tasks") if ot_move in c["ids"]]
    assert len(moves) == 1
    assert moves[0]["section_id"] == SCHEDULED_ID
    assert load_state(tmp_path)["tasks"]["default:t_move"]["section"] == "Scheduled"
    assert mcp.section_name(ot_move) == "Scheduled"


# --------------------------------------------------------------------------
# v0.4.0 part 1: project/section resolution, tools/list, missing sections


def test_missing_sections_without_create_sections_warns_once_and_moves_later(
    tmp_path,
):
    db = make_db(tmp_path)
    add_task(db, "t_abc", status="todo")
    mcp = FakeMcp()
    mcp.section_ids = {
        name: sid for name, sid in DEFAULT_SECTION_IDS.items() if name != "Todo"
    }
    mcp.tool_names = [
        name
        for name in ALL_TOOL_NAMES
        if name not in ("create_project", "create_sections")
    ]
    summary = run_sync(tmp_path, mcp, db)
    assert summary["created"] == 1
    assert summary["moved"] == 0
    assert summary["pending"] == 0
    assert summary["errors"] == []
    assert summary["section_missing"] >= 1
    assert mcp.tool_list_calls == 1
    assert mcp.tool_calls("create_sections") == []
    assert mcp.tool_calls("create_project") == []
    creates = mcp.tool_calls("create_tasks")
    assert len(creates) == 1
    item = creates[0]["items"][0]
    assert "section_id" not in item
    assert item["title"] == "Card"
    state = load_state(tmp_path)
    tools = state["meta"]["server_tools"]
    assert set(tools) == {"create_project", "create_sections", "at"}
    assert tools["create_project"] is False
    assert tools["create_sections"] is False
    assert isinstance(tools["at"], int)
    assert state["meta"]["warned"].get("missing_sections")
    entry = state["tasks"]["default:t_abc"]
    assert entry["ot_id"]
    assert entry["section"] is None
    assert entry["pending"] is False
    assert "last_error" not in entry
    ot_id = entry["ot_id"]
    assert mcp.tasks[ot_id]["section_id"] is None
    assert "Todo" not in state["project"]["sections"]
    assert "Triage" in state["project"]["sections"]
    log = (tmp_path / "sync.log").read_text("utf-8")
    assert log.count("is missing sections") == 1

    # unchanged tick: no crash, no pending/error, warn logged once, tools/list cached
    summary2 = run_sync(tmp_path, mcp, db)
    assert summary2["created"] == 0
    assert summary2["pending"] == 0
    assert summary2["errors"] == []
    assert summary2["section_missing"] >= 1
    assert mcp.tool_list_calls == 1
    assert (tmp_path / "sync.log").read_text("utf-8").count("is missing sections") == 1
    entry2 = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert entry2["section"] is None
    assert entry2["pending"] is False
    assert "last_error" not in entry2
    assert len(mcp.tool_calls("list_projects")) == 2

    # once the owner creates the section, the next tick moves the card into it
    mcp.section_ids["Todo"] = TODO_ID
    summary3 = run_sync(tmp_path, mcp, db)
    assert summary3["moved"] == 1
    assert summary3["section_missing"] == 0
    state3 = load_state(tmp_path)
    entry3 = state3["tasks"]["default:t_abc"]
    assert entry3["section"] == "Todo"
    assert entry3["pending"] is False
    assert mcp.section_name(ot_id) == "Todo"
    assert mcp.tasks[ot_id]["section_id"] == TODO_ID
    assert set(sync.DEFAULT_SECTION_ORDER) <= set(state3["project"]["sections"])
    assert (tmp_path / "sync.log").read_text("utf-8").count("is missing sections") == 1


def test_missing_sections_with_create_sections_creates_ordered_missing_only(
    tmp_path,
):
    db = make_db(tmp_path)
    add_task(db, "t_run", status="running")
    mcp = FakeMcp()
    mcp.section_ids = {"Triage": TRIAGE_ID, "Blocked": BLOCKED_ID}
    mcp.tool_names = ["create_sections"]
    summary = run_sync(tmp_path, mcp, db)
    assert summary["created"] == 1
    assert summary["moved"] == 0
    assert summary["pending"] == 0
    assert summary["errors"] == []
    assert summary["section_missing"] == 0
    calls = mcp.tool_calls("create_sections")
    assert len(calls) == 1
    assert calls[0]["project_id"] == PROJECT_ID
    assert calls[0]["items"] == [
        {"name": "Todo", "position": 1},
        {"name": "Scheduled", "position": 2},
        {"name": "Ready", "position": 3},
        {"name": "Running", "position": 4},
        {"name": "Review", "position": 6},
        {"name": "Done", "position": 7},
    ]
    state = load_state(tmp_path)
    assert set(state["project"]["sections"]) == set(sync.DEFAULT_SECTION_ORDER)
    assert state["project"]["sections"] == DEFAULT_SECTION_IDS
    tools = state["meta"]["server_tools"]
    assert tools["create_sections"] is True
    assert tools["create_project"] is False
    assert len(mcp.tool_calls("list_projects")) == 2
    assert mcp.tool_list_calls == 1
    entry = state["tasks"]["default:t_run"]
    assert entry["section"] == "Running"
    ot_id = entry["ot_id"]
    assert mcp.section_name(ot_id) == "Running"
    assert mcp.tasks[ot_id]["section_id"] == RUNNING_ID
    assert "is missing sections" not in (tmp_path / "sync.log").read_text("utf-8")


def test_create_sections_respects_custom_names_and_section_order(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_todo", "Next card", status="todo", created_at=100)
    add_task(db, "t_done", "Done card", status="done", created_at=200)
    mcp = FakeMcp()
    mcp.section_ids = {}
    mcp.tool_names = ["create_sections"]
    summary = run_sync(
        tmp_path,
        mcp,
        db,
        cfg_overrides={
            "section_todo": "Next",
            "section_done": "Shipped",
            "section_order": [
                "Done",
                "Todo",
                "Triage",
                "Scheduled",
                "Ready",
                "Running",
                "Blocked",
                "Review",
            ],
        },
    )
    expected_order = [
        "Shipped",
        "Next",
        "Triage",
        "Scheduled",
        "Ready",
        "Running",
        "Blocked",
        "Review",
    ]
    assert summary["created"] == 2
    assert summary["completed"] == 1
    calls = mcp.tool_calls("create_sections")
    assert len(calls) == 1
    assert calls[0]["items"] == [
        {"name": name, "position": index} for index, name in enumerate(expected_order)
    ]
    state = load_state(tmp_path)
    assert set(state["project"]["sections"]) == set(expected_order)
    assert set(state["project"]["sections"].values()) == {
        DEFAULT_SECTION_IDS.get(name, f"sec-{name.lower().replace(' ', '-')}")
        for name in expected_order
    }
    entry_todo = state["tasks"]["default:t_todo"]
    entry_done = state["tasks"]["default:t_done"]
    assert entry_todo["section"] == "Next"
    assert entry_done["section"] == "Shipped"
    assert mcp.section_name(entry_todo["ot_id"]) == "Next"
    assert mcp.section_name(entry_done["ot_id"]) == "Shipped"
    assert mcp.tasks[entry_done["ot_id"]]["completed"] is True


def test_missing_project_with_create_project_then_sections(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc", status="todo")
    mcp = FakeMcp()
    mcp.project_present = False
    mcp.tool_names = ["create_project", "create_sections"]
    summary = run_sync(tmp_path, mcp, db)
    assert summary["created"] == 1
    assert summary["pending"] == 0
    assert summary["errors"] == []
    assert summary["section_missing"] == 0
    assert mcp.tool_calls("create_project") == [
        {"workspace": "MyWorkspace", "name": "Kanban"}
    ]
    section_calls = mcp.tool_calls("create_sections")
    assert len(section_calls) == 1
    assert section_calls[0]["project_id"] == PROJECT_ID
    assert section_calls[0]["items"] == [
        {"name": name, "position": index}
        for index, name in enumerate(sync.DEFAULT_SECTION_ORDER)
    ]
    state = load_state(tmp_path)
    assert state["project"]["name"] == "Kanban"
    assert set(state["project"]["sections"]) == set(sync.DEFAULT_SECTION_ORDER)
    assert state["project"]["sections"] == DEFAULT_SECTION_IDS
    entry = state["tasks"]["default:t_abc"]
    assert entry["section"] == "Todo"
    assert mcp.section_name(entry["ot_id"]) == "Todo"
    assert mcp.tasks[entry["ot_id"]]["section_id"] == TODO_ID
    assert len(mcp.tool_calls("list_projects")) == 3
    assert mcp.tool_list_calls == 1
    tools = state["meta"]["server_tools"]
    assert tools["create_project"] is True
    assert tools["create_sections"] is True


def test_missing_project_without_tools_warns_once_and_preserves_pending(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc", status="todo")
    mcp = FakeMcp()
    mcp.project_present = False
    mcp.tool_names = []
    future = time.time() + 500
    saved_entry = {
        "ot_id": None,
        "status": "todo",
        "section": None,
        "seen": ["status:todo"],
        "last_comment_id": 0,
        "pending": True,
        "attempts": 2,
        "next_retry_at": future,
        "last_error": "previous failure",
    }
    saved_state = {
        "version": 1,
        "project": {},
        "tasks": {"default:t_abc": saved_entry},
        "meta": {
            "warned": {},
            "migrations": {"v040_sections": True},
            "bootstrap": {"done": True, "at": 1, "cards": 1},
            "pacer": {"tokens": 5.0, "day_items": 3, "updated_at": time.time()},
        },
    }
    (tmp_path / "state.json").write_text(json.dumps(saved_state), "utf-8")
    summary = run_sync(tmp_path, mcp, db)
    assert summary["created"] == 0
    assert summary["pending"] == 0
    assert summary["errors"] == []
    assert mcp.tool_calls("create_project") == []
    assert mcp.tool_calls("create_sections") == []
    assert mcp.tool_calls("create_tasks") == []
    assert len(mcp.tool_calls("list_projects")) == 1
    assert mcp.tool_list_calls == 1
    log1 = (tmp_path / "sync.log").read_text("utf-8")
    assert log1.count("not found") == 1
    state = load_state(tmp_path)
    assert state["meta"]["warned"].get("missing_project")
    assert not state["meta"]["warned"].get("missing_sections")
    assert state["tasks"]["default:t_abc"] == saved_entry
    assert state["meta"]["pacer"]["tokens"] == 5.0
    assert state["meta"]["bootstrap"] == {"done": True, "at": 1, "cards": 1}
    # second tick: no repeated log, no repeated tools/list, nothing modified
    summary2 = run_sync(tmp_path, mcp, db)
    assert summary2["created"] == 0
    assert summary2["pending"] == 0
    assert summary2["errors"] == []
    assert len(mcp.tool_calls("list_projects")) == 2
    assert mcp.tool_list_calls == 1
    assert (tmp_path / "sync.log").read_text("utf-8") == log1
    assert load_state(tmp_path)["tasks"]["default:t_abc"] == saved_entry


def test_tools_list_error_recorded_unavailable_and_warns_once(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc", status="todo")
    mcp = FakeMcp()
    mcp.section_ids = {
        name: sid for name, sid in DEFAULT_SECTION_IDS.items() if name != "Review"
    }
    mcp.tool_names = []
    mcp.fail_tools["tools/list"] = sync.McpError("HTTP 503", code=503)
    summary = run_sync(tmp_path, mcp, db)
    assert summary["created"] == 1
    assert summary["pending"] == 0
    assert summary["errors"] == []
    assert mcp.tool_list_calls == 1
    state = load_state(tmp_path)
    tools = state["meta"]["server_tools"]
    assert tools["create_project"] is False
    assert tools["create_sections"] is False
    assert isinstance(tools["at"], int)
    assert tools["error"] is True
    assert state["meta"]["warned"].get("missing_sections")
    assert "Review" not in state["project"]["sections"]
    assert "Todo" in state["project"]["sections"]
    log1 = (tmp_path / "sync.log").read_text("utf-8")
    assert log1.count("is missing sections") == 1
    summary2 = run_sync(tmp_path, mcp, db)
    assert summary2["pending"] == 0
    assert mcp.tool_list_calls == 1
    assert (tmp_path / "sync.log").read_text("utf-8").count("is missing sections") == 1


def test_tools_list_error_cache_expires_after_short_ttl(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc", status="todo")
    mcp = FakeMcp()
    mcp.section_ids = {
        name: sid for name, sid in DEFAULT_SECTION_IDS.items() if name != "Review"
    }
    mcp.tool_names = []
    mcp.fail_tools["tools/list"] = sync.McpError("HTTP 503", code=503)
    summary = run_sync(tmp_path, mcp, db)
    assert summary["created"] == 1
    assert summary["errors"] == []
    assert mcp.tool_list_calls == 1
    state = load_state(tmp_path)
    tools = state["meta"]["server_tools"]
    assert tools["error"] is True
    assert tools["create_project"] is False
    assert tools["create_sections"] is False
    log1 = (tmp_path / "sync.log").read_text("utf-8")
    assert log1.count("is missing sections") == 1

    # Immediate second tick stays within the short error TTL: no retry.
    summary2 = run_sync(tmp_path, mcp, db)
    assert summary2["errors"] == []
    assert mcp.tool_list_calls == 1

    # Fail hook was consumed (popped); age the cached error past 120s.
    old_at = tools["at"]
    state = load_state(tmp_path)
    state["meta"]["server_tools"]["at"] = int(time.time()) - 121
    (tmp_path / "state.json").write_text(json.dumps(state), "utf-8")
    summary3 = run_sync(tmp_path, mcp, db)
    assert summary3["errors"] == []
    assert mcp.tool_list_calls == 2
    tools2 = load_state(tmp_path)["meta"]["server_tools"]
    assert tools2["create_project"] is False
    assert tools2["create_sections"] is False
    assert not tools2.get("error")
    assert isinstance(tools2["at"], int)
    assert tools2["at"] >= old_at
    assert (tmp_path / "sync.log").read_text("utf-8").count("is missing sections") == 1


def test_tools_list_error_ttl_capped_by_smaller_config(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc", status="todo")
    mcp = FakeMcp()
    mcp.section_ids = {
        name: sid for name, sid in DEFAULT_SECTION_IDS.items() if name != "Review"
    }
    mcp.tool_names = ["create_sections"]
    mcp.fail_tools["tools/list"] = sync.McpError("HTTP 503", code=503)
    cfg = {"project_cache_ttl_seconds": 20}
    summary = run_sync(tmp_path, mcp, db, cfg_overrides=cfg)
    assert summary["errors"] == []
    assert mcp.tool_list_calls == 1
    state = load_state(tmp_path)
    assert state["meta"]["server_tools"]["error"] is True
    old_at = state["meta"]["server_tools"]["at"]

    state["meta"]["server_tools"]["at"] = int(time.time()) - 21
    (tmp_path / "state.json").write_text(json.dumps(state), "utf-8")
    summary2 = run_sync(tmp_path, mcp, db, cfg_overrides=cfg)
    assert summary2["errors"] == []
    assert mcp.tool_list_calls == 2
    tools2 = load_state(tmp_path)["meta"]["server_tools"]
    assert tools2["create_sections"] is True
    assert tools2["create_project"] is False
    assert not tools2.get("error")
    assert tools2["at"] >= old_at


def test_tools_list_budget_error_stops_tick_without_caching_unavailable(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc", status="todo")
    mcp = FakeMcp()
    mcp.section_ids = {
        name: sid for name, sid in DEFAULT_SECTION_IDS.items() if name != "Review"
    }
    mcp.tool_names = ["create_sections"]
    mcp.fail_tools["tools/list"] = sync.McpError(
        "sync budget exhausted", code="budget", budget=True
    )
    summary = run_sync(tmp_path, mcp, db)
    assert summary["created"] == 0
    assert summary["pending"] == 0
    assert summary["errors"] == []
    assert mcp.tool_list_calls == 1
    assert mcp.tool_calls("create_tasks") == []
    assert mcp.tool_calls("create_sections") == []
    state = load_state(tmp_path)
    assert "server_tools" not in (state.get("meta") or {})
    assert not state["meta"]["warned"].get("missing_sections")

    # next tick succeeds and caches the successful lookup
    summary2 = run_sync(tmp_path, mcp, db)
    assert summary2["created"] == 1
    assert summary2["errors"] == []
    assert mcp.tool_list_calls == 2
    tools = load_state(tmp_path)["meta"]["server_tools"]
    assert tools["create_sections"] is True
    assert tools["create_project"] is False


def test_create_sections_failure_warns_and_continues(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc", status="todo")
    mcp = FakeMcp()
    mcp.section_ids = {
        name: sid for name, sid in DEFAULT_SECTION_IDS.items() if name != "Todo"
    }
    mcp.tool_names = ["create_sections"]
    mcp.fail_create_sections = sync.McpError("HTTP 503", code=503)
    summary = run_sync(tmp_path, mcp, db)
    assert summary["created"] == 1
    assert summary["pending"] == 0
    assert summary["errors"] == []
    assert summary["section_missing"] >= 1
    assert len(mcp.tool_calls("create_sections")) == 1
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert entry["section"] is None
    assert "section_id" not in mcp.tool_calls("create_tasks")[0]["items"][0]
    log = (tmp_path / "sync.log").read_text("utf-8")
    assert "create_sections failed" in log
    assert log.count("is missing sections") == 1


def test_mcp_client_list_tools_parses_tool_response(monkeypatch):
    calls = []

    class FakeResponse:
        def __init__(self, payload):
            self.payload = payload

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return json.dumps(self.payload).encode("utf-8")

    def fake_urlopen(req, timeout=None):
        body = json.loads(req.data.decode("utf-8"))
        calls.append(body.get("method"))
        if body.get("method") == "tools/list":
            result = {
                "tools": [
                    {"name": "create_sections"},
                    {"name": "create_project"},
                    {"nope": 1},
                    "junk",
                ]
            }
        else:
            result = {"serverInfo": {"name": "fake"}}
        return FakeResponse({"jsonrpc": "2.0", "id": body.get("id"), "result": result})

    monkeypatch.setattr(sync.urllib.request, "urlopen", fake_urlopen)
    client = sync.McpClient("https://example.invalid/mcp", TOKEN)
    tools = client.list_tools()
    assert tools == [
        {"name": "create_sections"},
        {"name": "create_project"},
        {"nope": 1},
    ]
    assert calls == ["initialize", "tools/list"]


# --------------------------------------------------------------------------
# v0.4.0 part 1: first-run bootstrap / backfill


BOOTSTRAP_STATUSES = [
    "triage",
    "todo",
    "ready",
    "scheduled",
    "running",
    "blocked",
    "review",
    "done",
    "archived",
]
BOOTSTRAP_SECTION_BY_STATUS = {
    "triage": "Triage",
    "todo": "Todo",
    "ready": "Ready",
    "scheduled": "Scheduled",
    "running": "Running",
    "blocked": "Blocked",
    "review": "Review",
    "done": "Done",
    "archived": "Done",
}
BOOTSTRAP_PRIORITY = {
    "triage": 3,
    "todo": 2,
    "ready": 1,
    "scheduled": 0,
    "running": 3,
    "blocked": 2,
    "review": 1,
    "done": 0,
    "archived": 0,
}
BOOTSTRAP_ASSIGNEE = {
    "triage": "agent_a",
    "todo": "default",
    "ready": "agent_b",
    "scheduled": "agent_c",
    "running": "agent_d",
    "blocked": "agent_a",
    "review": "agent_b",
    "done": "agent_a",
    "archived": "guest",
}


def _seed_bootstrap_board(db: Path) -> None:
    for index, status in enumerate(BOOTSTRAP_STATUSES):
        add_task(
            db,
            f"c_{status}",
            f"Title {status}",
            status=status,
            assignee=BOOTSTRAP_ASSIGNEE[status],
            body=f"Body {status}",
            priority=BOOTSTRAP_PRIORITY[status],
            created_at=100 + index,
        )


def test_bootstrap_helper_mixed_statuses_fields_and_no_comments(tmp_path):
    db = make_db(tmp_path)
    _seed_bootstrap_board(db)
    add_comment(db, "c_todo", "agent_a", "existing hermes note")
    add_event(db, "c_blocked", "blocked", {"reason": "waiting on credentials"})
    mcp = FakeMcp()
    engine, state, ok = bootstrap_only(tmp_path, mcp, db)
    assert ok is True
    # bootstrap itself never posts comments, even for existing comments/blocked
    assert mcp.tool_calls("add_comment") == []
    assert mcp.comments == {}
    creates = mcp.tool_calls("create_tasks")
    assert len(creates) == 1
    assert creates[0]["client_request_id"].startswith("hermes-kanban-default-batch-")
    items = creates[0]["items"]
    assert len(items) == len(BOOTSTRAP_STATUSES)
    card_by_id = {
        card["id"]: card for card in sync.read_cards(db, include_archived=True)
    }
    by_title = {item["title"]: item for item in items}
    for status in BOOTSTRAP_STATUSES:
        tid = f"c_{status}"
        section_name = BOOTSTRAP_SECTION_BY_STATUS[status]
        ot_priority = sync.hermes_priority_to_ot(BOOTSTRAP_PRIORITY[status])
        profile = BOOTSTRAP_ASSIGNEE[status]
        ot_assignee = engine._assignee_for(profile)
        item = by_title[f"Title {status}"]
        assert item["project_id"] == PROJECT_ID
        assert item["section_id"] == DEFAULT_SECTION_IDS[section_name]
        assert item["priority"] == ot_priority
        assert f"Body {status}" in item["description"]
        assert f"Hermes card {tid}" in item["description"]
        if ot_assignee is None:
            assert "assignee" not in item, status
        else:
            assert item["assignee"] == ot_assignee, status
        entry = state["tasks"][f"default:{tid}"]
        assert entry["ot_id"]
        assert entry["status"] == status
        assert entry["last_status"] == status
        assert entry["section"] == section_name
        assert entry["assignee"] == ot_assignee
        assert entry["completed"] is (status in ("done", "archived"))
        assert entry["seen"] == [f"status:{status}"]
        assert entry["last_comment_id"] == 0
        assert entry["title"] == f"Title {status}"
        assert isinstance(entry["synced_at"], int) and entry["synced_at"] > 0
        assert entry["pending"] is False
        card = card_by_id[tid]
        assert entry["snap"] == sync.ot_snapshot(card, TOKEN, ot_assignee)
        assert entry["hsnap"] == sync.hermes_snapshot(card, TOKEN)
        assert entry["snap"]["title"] == f"Title {status}"
        assert entry["hsnap"]["title"] == f"Title {status}"
    completes = mcp.tool_calls("complete_tasks")
    assert len(completes) == 1
    expected_done_ids = {
        state["tasks"]["default:c_done"]["ot_id"],
        state["tasks"]["default:c_archived"]["ot_id"],
    }
    assert set(completes[0]["ids"]) == expected_done_ids
    names = [name for name, _ in mcp.calls]
    assert names.index("create_tasks") < names.index("complete_tasks")
    assert "add_comment" not in names
    bootstrap_meta = state["meta"]["bootstrap"]
    assert bootstrap_meta["done"] is True
    assert bootstrap_meta["cards"] == len(BOOTSTRAP_STATUSES)
    assert isinstance(bootstrap_meta["at"], int) and bootstrap_meta["at"] > 0


def test_bootstrap_full_tick_mixed_board_and_rerun_is_noop(tmp_path):
    db = make_db(tmp_path)
    _seed_bootstrap_board(db)
    mcp = FakeMcp()
    summary = run_sync(tmp_path, mcp, db)
    assert summary["created"] == 9
    assert summary["completed"] == 2
    assert summary["updated"] == 0
    assert summary["moved"] == 0
    assert summary["pending"] == 0
    assert summary["errors"] == []
    assert summary["section_missing"] == 0
    names = [name for name, _ in mcp.calls]
    assert names.index("create_tasks") < names.index("complete_tasks")
    creates = mcp.tool_calls("create_tasks")
    assert len(creates) == 1 and len(creates[0]["items"]) == 9
    completes = mcp.tool_calls("complete_tasks")
    assert len(completes) == 1 and len(completes[0]["ids"]) == 2
    state = load_state(tmp_path)
    ot_done = state["tasks"]["default:c_done"]["ot_id"]
    ot_arch = state["tasks"]["default:c_archived"]["ot_id"]
    assert set(completes[0]["ids"]) == {ot_done, ot_arch}
    for ot_id in (ot_done, ot_arch):
        assert mcp.tasks[ot_id]["completed"] is True
    assert state["meta"]["bootstrap"]["done"] is True
    assert state["meta"]["bootstrap"]["cards"] == 9
    assert state["tasks"]["default:c_scheduled"]["section"] == "Scheduled"
    assert state["tasks"]["default:c_running"]["section"] == "Running"
    assert state["tasks"]["default:c_review"]["section"] == "Review"
    assert state["tasks"]["default:c_archived"]["section"] == "Done"
    # The only comment in the tick is the forward-pass blocked digest, after writes.
    for args in mcp.tool_calls("add_comment"):
        assert args["body"].startswith("Blocked:")
    if mcp.tool_calls("add_comment"):
        assert names.index("complete_tasks") < names.index("add_comment")
    state_mtime = (tmp_path / "state.json").stat().st_mtime_ns
    write_names = (
        "create_tasks",
        "move_tasks",
        "complete_tasks",
        "update_tasks",
        "add_comment",
    )
    writes_before = {name: len(mcp.tool_calls(name)) for name in write_names}
    summary2 = run_sync(tmp_path, mcp, db)
    assert summary2["created"] == 0
    assert summary2["updated"] == 0
    assert summary2["completed"] == 0
    assert summary2["pending"] == 0
    assert summary2["errors"] == []
    for name in write_names:
        assert len(mcp.tool_calls(name)) == writes_before[name], name
    assert (tmp_path / "state.json").stat().st_mtime_ns == state_mtime
    assert len(mcp.tool_calls("list_projects")) == 1


def test_bootstrap_rerun_is_noop_no_log_or_state_write(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_todo", "Todo", status="todo", created_at=100)
    add_task(db, "t_done", "Done", status="done", created_at=200)
    add_task(db, "t_arch", "Arch", status="archived", created_at=300)
    mcp = FakeMcp()
    summary = run_sync(tmp_path, mcp, db)
    assert summary["created"] == 3
    assert summary["completed"] == 2
    assert load_state(tmp_path)["meta"]["bootstrap"]["done"] is True
    log_before = (tmp_path / "sync.log").read_text("utf-8")
    state_mtime = (tmp_path / "state.json").stat().st_mtime_ns
    writes_before = {
        name: len(mcp.tool_calls(name))
        for name in (
            "create_tasks",
            "move_tasks",
            "complete_tasks",
            "update_tasks",
            "add_comment",
        )
    }
    summary2 = run_sync(tmp_path, mcp, db)
    assert summary2["created"] == 0
    assert summary2["completed"] == 0
    assert summary2["pending"] == 0
    assert summary2["errors"] == []
    assert summary2["reverse_pending"] == 0
    for name, count in writes_before.items():
        assert len(mcp.tool_calls(name)) == count, name
    assert (tmp_path / "sync.log").read_text("utf-8") == log_before
    assert (tmp_path / "state.json").stat().st_mtime_ns == state_mtime


def test_bootstrap_batch_failure_resumes_with_same_request_id(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t1", "One")
    add_task(db, "t2", "Two", created_at=200)
    mcp = FakeMcp()
    request_ids = []
    orig_call_tool = mcp.call_tool

    def wrapped(name, arguments):
        if name == "create_tasks":
            request_ids.append(arguments["client_request_id"])
            if len(request_ids) == 1:
                raise sync.McpError("HTTP 503", code=503)
        return orig_call_tool(name, arguments)

    mcp.call_tool = wrapped
    summary = run_sync(tmp_path, mcp, db)
    assert summary["created"] == 0
    assert summary["pending"] == 2
    state = load_state(tmp_path)
    assert not (state["meta"].get("bootstrap") or {}).get("done")
    for tid in ("t1", "t2"):
        entry = state["tasks"][f"default:{tid}"]
        assert entry["ot_id"] is None
        assert entry["pending"] is True
        assert entry["attempts"] == 1
    assert mcp.tasks == {}
    summary2 = run_sync(tmp_path, mcp, db)
    assert summary2["created"] == 2
    assert summary2["pending"] == 0
    assert request_ids[0] == request_ids[1]
    assert request_ids[0].startswith("hermes-kanban-default-batch-")
    assert len(mcp.tasks) == 2
    state2 = load_state(tmp_path)
    assert state2["meta"]["bootstrap"]["done"] is True
    assert state2["meta"]["bootstrap"]["cards"] == 2
    for tid in ("t1", "t2"):
        entry = state2["tasks"][f"default:{tid}"]
        assert entry["ot_id"] and entry["pending"] is False
        assert "last_error" not in entry


def test_bootstrap_pacing_stop_leaves_undone_and_resumes_next_tick(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t1", "One")
    add_task(db, "t2", "Two", created_at=200)
    mcp = FakeMcp()
    summary = run_sync(tmp_path, mcp, db, cfg_overrides={"daily_item_limit": 1})
    assert summary["created"] == 0
    assert summary["paced"] >= 1
    assert mcp.tool_calls("create_tasks") == []
    state = load_state(tmp_path)
    assert not (state["meta"].get("bootstrap") or {}).get("done")
    for tid in ("t1", "t2"):
        entry = state["tasks"][f"default:{tid}"]
        assert entry["ot_id"] is None
        assert entry["pending"] is False
    summary2 = run_sync(tmp_path, mcp, db)
    assert summary2["created"] == 2
    assert len(mcp.tasks) == 2
    state2 = load_state(tmp_path)
    assert state2["meta"]["bootstrap"]["done"] is True
    assert state2["meta"]["bootstrap"]["cards"] == 2


def test_bootstrap_budget_stop_leaves_undone_and_resumes_next_tick(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t1", "One")
    mcp = FakeMcp()
    cfg = make_cfg(tmp_path)
    engine = sync.SyncEngine(
        cfg,
        client=mcp,
        db_path=db,
        state_path=tmp_path / "state.json",
        token=TOKEN,
        deadline=time.monotonic() - 1,
    )
    summary = engine.reconcile(board="default")
    assert summary["created"] == 0
    assert mcp.tool_calls("create_tasks") == []
    state = load_state(tmp_path)
    assert not (state["meta"].get("bootstrap") or {}).get("done")
    assert state["tasks"]["default:t1"]["ot_id"] is None
    summary2 = run_sync(tmp_path, mcp, db)
    assert summary2["created"] == 1
    assert load_state(tmp_path)["meta"]["bootstrap"]["done"] is True
    assert mcp.tasks


def test_bootstrap_per_item_create_failure_pending_backoff_retry(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t1", "One")
    add_task(db, "t2", "Two", created_at=200)
    add_task(db, "t3", "Three", created_at=300)
    mcp = FakeMcp()
    mcp.fail_create_titles.add("Two")
    overrides = {"retry_backoff_seconds": 15}
    before = time.time()
    summary = run_sync(tmp_path, mcp, db, cfg_overrides=overrides)
    after = time.time()
    assert summary["created"] == 2
    assert summary["pending"] == 1
    state = load_state(tmp_path)
    assert not (state["meta"].get("bootstrap") or {}).get("done")
    failed = state["tasks"]["default:t2"]
    assert failed["ot_id"] is None
    assert failed["pending"] is True
    assert failed["attempts"] == 1
    assert before + 14 <= failed["next_retry_at"] <= after + 16
    assert "create_tasks item failed" in failed["last_error"]
    for tid in ("t1", "t3"):
        entry = state["tasks"][f"default:{tid}"]
        assert entry["ot_id"]
        assert entry["pending"] is False
    calls_before = len(mcp.tool_calls("create_tasks"))
    summary2 = run_sync(tmp_path, mcp, db, cfg_overrides=overrides)
    assert summary2["created"] == 0
    assert len(mcp.tool_calls("create_tasks")) == calls_before
    assert not (load_state(tmp_path)["meta"].get("bootstrap") or {}).get("done")
    state = load_state(tmp_path)
    state["tasks"]["default:t2"]["next_retry_at"] = 0
    (tmp_path / "state.json").write_text(json.dumps(state), "utf-8")
    mcp.fail_create_titles.clear()
    summary3 = run_sync(tmp_path, mcp, db, cfg_overrides=overrides)
    assert summary3["created"] == 1
    assert summary3["pending"] == 0
    state3 = load_state(tmp_path)
    assert state3["meta"]["bootstrap"]["done"] is True
    entry = state3["tasks"]["default:t2"]
    assert entry["ot_id"] and entry["pending"] is False
    assert "attempts" not in entry and "next_retry_at" not in entry
    assert len(mcp.tasks) == 3
    creates = mcp.tool_calls("create_tasks")
    assert [len(call["items"]) for call in creates] == [3, 1]


def test_bootstrap_skips_adoptable_card_and_completes_bootstrap(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc", "Same title", status="todo", created_at=100)
    add_task(db, "t_new", "New card", status="todo", created_at=200)
    mcp = FakeMcp()
    mcp.tasks["ot-adopt"] = {
        "id": "ot-adopt",
        "title": "Same title",
        "description": "Body\n\nHermes card t_abc",
        "project_id": PROJECT_ID,
        "section_id": TODO_ID,
        "completed": False,
        "assignee": "AgentA",
        "priority": 4,
    }
    summary = run_sync(tmp_path, mcp, db)
    assert summary["created"] == 1
    creates = mcp.tool_calls("create_tasks")
    assert len(creates) == 1
    assert [item["title"] for item in creates[0]["items"]] == ["New card"]
    state = load_state(tmp_path)
    assert state["meta"]["bootstrap"]["done"] is True
    assert state["meta"]["bootstrap"]["cards"] == 2
    adopted = state["tasks"]["default:t_abc"]
    assert adopted["ot_id"] == "ot-adopt"
    assert adopted["adopted"] is True
    assert state["tasks"]["default:t_new"]["ot_id"] != "ot-adopt"


def test_scoped_reconcile_does_not_bootstrap(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "A", "Card A", status="todo")
    add_task(db, "B", "Card B", status="todo", created_at=200)
    mcp = FakeMcp()
    summary = run_sync(tmp_path, mcp, db, task_id="A")
    assert summary["created"] == 1
    state = load_state(tmp_path)
    assert not (state["meta"].get("bootstrap") or {}).get("done")
    assert "default:A" in state["tasks"]
    assert "default:B" not in state["tasks"]
    summary2 = run_sync(tmp_path, mcp, db)
    assert summary2["created"] == 1
    state2 = load_state(tmp_path)
    assert state2["meta"]["bootstrap"]["done"] is True
    assert "default:B" in state2["tasks"]
    assert len(mcp.tasks) == 2
    assert len(mcp.tool_calls("create_tasks")) == 2


def test_bootstrap_chunks_done_and_archived_completions_by_50(tmp_path):
    db = make_db(tmp_path)
    total = 55
    for index in range(total):
        status = "archived" if index % 10 == 0 else "done"
        add_task(
            db, f"c{index:03d}", f"Title {index}", status=status, created_at=100 + index
        )
    mcp = FakeMcp()
    summary = run_sync(tmp_path, mcp, db)
    assert summary["created"] == total
    assert summary["completed"] == total
    assert summary["pending"] == 0
    creates = mcp.tool_calls("create_tasks")
    assert [len(call["items"]) for call in creates] == [50, 5]
    completes = mcp.tool_calls("complete_tasks")
    assert [len(call["ids"]) for call in completes] == [50, 5]
    assert all(len(call["ids"]) <= 50 for call in completes)
    assert sum(len(call["ids"]) for call in completes) == total
    assert sorted(tid for call in completes for tid in call["ids"]) == sorted(mcp.tasks)
    assert all(task["completed"] for task in mcp.tasks.values())
    state = load_state(tmp_path)
    assert state["meta"]["bootstrap"]["done"] is True
    assert state["meta"]["bootstrap"]["cards"] == total
    for index in range(total):
        status = "archived" if index % 10 == 0 else "done"
        entry = state["tasks"][f"default:c{index:03d}"]
        assert entry["completed"] is True
        assert entry["section"] == "Done"
        assert entry["seen"] == [f"status:{status}"]


# --------------------------------------------------------------------------
# v0.4.0 part 1: Hermes -> OpenTodo content updates (update_tasks)


def test_forward_create_sends_priority_and_records_snapshots(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_first", "First", status="todo")
    mcp = FakeMcp()
    run_sync(tmp_path, mcp, db)
    add_task(
        db,
        "t_new",
        "Second",
        status="todo",
        assignee="agent_b",
        priority=3,
        body="Second body",
        created_at=200,
    )
    summary = run_sync(tmp_path, mcp, db)
    assert summary["created"] == 1
    creates = mcp.tool_calls("create_tasks")
    assert len(creates) == 2
    item = creates[-1]["items"][0]
    assert item["priority"] == 1
    assert item["assignee"] == "AgentB"
    assert item["section_id"] == TODO_ID
    assert item["description"] == "Second body\n\nHermes card t_new"
    entry = load_state(tmp_path)["tasks"]["default:t_new"]
    assert entry["ot_id"]
    assert entry["snap"] == {
        "title": "Second",
        "description": "Second body\n\nHermes card t_new",
        "priority": 1,
        "assignee": "AgentB",
    }
    card = [c for c in sync.read_cards(db) if c["id"] == "t_new"][0]
    assert entry["hsnap"] == sync.hermes_snapshot(card, TOKEN)
    assert entry["assignee"] == "AgentB"
    assert entry["pending"] is False


def test_content_edit_title_only_updates_title_and_refreshes_snapshots(tmp_path):
    db, mcp, ot_id = seed_synced_card(tmp_path)
    old = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert old["snap"]["title"] == "Card"
    assert old["hsnap"]["title"] == "Card"
    old_description = old["snap"]["description"]
    set_task_fields(db, "t_abc", title="New title")
    summary = run_sync(tmp_path, mcp, db)
    calls = mcp.tool_calls("update_tasks")
    assert len(calls) == 1
    assert calls[0]["items"] == [{"id": ot_id, "title": "New title"}]
    assert summary["updated"] == 1
    assert mcp.tasks[ot_id]["title"] == "New title"
    assert mcp.tasks[ot_id]["description"] == old_description
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert entry["hsnap"]["title"] == "New title"
    assert entry["snap"]["title"] == "New title"
    assert entry["title"] == "New title"
    assert entry["pending"] is False
    assert "last_error" not in entry
    summary2 = run_sync(tmp_path, mcp, db)
    assert summary2["updated"] == 0
    assert len(mcp.tool_calls("update_tasks")) == 1


def test_content_edit_body_only_updates_description_with_footer_and_excerpt(tmp_path):
    db, mcp, ot_id = seed_synced_card(tmp_path)
    new_body = "New body " + "y" * 1000
    set_task_fields(db, "t_abc", body=new_body)
    summary = run_sync(tmp_path, mcp, db)
    calls = mcp.tool_calls("update_tasks")
    assert len(calls) == 1
    items = calls[0]["items"]
    assert len(items) == 1
    item = items[0]
    assert set(item) == {"id", "description"}
    desc = item["description"]
    footer = "\n\nHermes card t_abc"
    assert desc.endswith(footer)
    assert desc.startswith("New body")
    assert len(desc) <= 800 + len(footer)
    assert mcp.tasks[ot_id]["description"] == desc
    assert summary["updated"] == 1
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert entry["hsnap"]["body"].startswith("New body")
    assert len(entry["hsnap"]["body"]) <= 800
    assert entry["snap"]["description"] == desc


def test_content_edit_priority_only_maps_between_hermes_and_opentodo(tmp_path):
    db, mcp, ot_id = seed_synced_card(tmp_path)
    for hermes_priority, ot_priority in ((3, 1), (2, 2), (1, 3), (0, 4)):
        set_task_fields(db, "t_abc", priority=hermes_priority)
        summary = run_sync(tmp_path, mcp, db)
        calls = mcp.tool_calls("update_tasks")
        assert calls[-1]["items"] == [{"id": ot_id, "priority": ot_priority}]
        assert summary["updated"] == 1
        assert mcp.tasks[ot_id]["priority"] == ot_priority
        entry = load_state(tmp_path)["tasks"]["default:t_abc"]
        assert entry["hsnap"]["priority"] == hermes_priority
        assert entry["snap"]["priority"] == ot_priority
    assert len(mcp.tool_calls("update_tasks")) == 4


def test_content_edit_assignee_mapped_unmapped_and_cleared(tmp_path):
    db, mcp, ot_id = seed_synced_card(tmp_path)
    set_task_fields(db, "t_abc", assignee="agent_b")
    summary = run_sync(tmp_path, mcp, db)
    assert mcp.tool_calls("update_tasks")[-1]["items"] == [
        {"id": ot_id, "assignee": "AgentB"}
    ]
    assert summary["updated"] == 1
    assert mcp.tasks[ot_id]["assignee"] == "AgentB"
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert entry["hsnap"]["assignee"] == "agent_b"
    assert entry["snap"]["assignee"] == "AgentB"
    assert entry["assignee"] == "AgentB"
    # unmapped profile sends assignee: null (Q4)
    set_task_fields(db, "t_abc", assignee="guest")
    summary = run_sync(tmp_path, mcp, db)
    assert mcp.tool_calls("update_tasks")[-1]["items"] == [
        {"id": ot_id, "assignee": None}
    ]
    assert summary["updated"] == 1
    assert mcp.tasks[ot_id]["assignee"] is None
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert entry["hsnap"]["assignee"] == "guest"
    assert entry["snap"]["assignee"] is None
    assert entry["assignee"] is None
    # cleared assignee also sends assignee: null
    set_task_fields(db, "t_abc", assignee="")
    summary = run_sync(tmp_path, mcp, db)
    assert mcp.tool_calls("update_tasks")[-1]["items"] == [
        {"id": ot_id, "assignee": None}
    ]
    assert summary["updated"] == 1
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert entry["hsnap"]["assignee"] is None
    assert entry["snap"]["assignee"] is None
    assert len(mcp.tool_calls("update_tasks")) == 3


def test_content_edit_combined_changes_one_update_all_fields(tmp_path):
    db, mcp, ot_id = seed_synced_card(tmp_path)
    set_task_fields(
        db,
        "t_abc",
        title="All new",
        body="Brand new body",
        priority=3,
        assignee="agent_b",
    )
    summary = run_sync(tmp_path, mcp, db)
    calls = mcp.tool_calls("update_tasks")
    assert len(calls) == 1
    item = calls[0]["items"][0]
    assert item == {
        "id": ot_id,
        "title": "All new",
        "description": "Brand new body\n\nHermes card t_abc",
        "priority": 1,
        "assignee": "AgentB",
    }
    assert summary["updated"] == 1
    assert mcp.tasks[ot_id]["title"] == "All new"
    assert mcp.tasks[ot_id]["description"] == "Brand new body\n\nHermes card t_abc"
    assert mcp.tasks[ot_id]["priority"] == 1
    assert mcp.tasks[ot_id]["assignee"] == "AgentB"
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    card = [c for c in sync.read_cards(db) if c["id"] == "t_abc"][0]
    assert entry["snap"] == sync.ot_snapshot(card, TOKEN, "AgentB")
    assert entry["hsnap"] == sync.hermes_snapshot(card, TOKEN)
    summary2 = run_sync(tmp_path, mcp, db)
    assert summary2["updated"] == 0
    assert len(mcp.tool_calls("update_tasks")) == 1


def test_unchanged_card_sends_no_update_on_rerun(tmp_path):
    db, mcp, ot_id = seed_synced_card(tmp_path)
    summary = run_sync(tmp_path, mcp, db)
    assert summary["updated"] == 0
    assert summary["created"] == 0
    assert mcp.tool_calls("update_tasks") == []
    assert len(mcp.tool_calls("create_tasks")) == 1


def test_card_needs_sync_reflects_snapshot_section_and_pending(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc", title="Card", body="Body", assignee="agent_a", priority=0)
    card = sync.read_cards(db)[0]
    engine = sync.SyncEngine(
        make_cfg(tmp_path),
        client=FakeMcp(),
        db_path=db,
        state_path=tmp_path / "state.json",
        token=TOKEN,
    )
    entry = {
        "ot_id": "ot-1",
        "status": "todo",
        "last_status": "todo",
        "section": "Todo",
        "seen": [],
        "last_comment_id": 0,
        "pending": False,
        "completed": False,
        "gone": False,
        "hsnap": sync.hermes_snapshot(card, TOKEN),
    }
    assert engine._card_needs_sync(entry, card, "todo") is False
    assert engine._card_needs_sync(dict(entry, title="x"), card, "todo") is False
    assert engine._card_needs_sync(entry, dict(card, title="Other"), "todo") is True
    assert engine._card_needs_sync(entry, dict(card, body="Other body"), "todo") is True
    assert engine._card_needs_sync(entry, dict(card, priority=2), "todo") is True
    assert (
        engine._card_needs_sync(entry, dict(card, assignee="agent_b"), "todo") is True
    )
    assert engine._card_needs_sync(dict(entry, section="Done"), card, "todo") is True
    assert engine._card_needs_sync(dict(entry, pending=True), card, "todo") is True
    assert engine._card_needs_sync(dict(entry, ot_id=None), card, "todo") is True
    assert engine._card_needs_sync(None, card, "todo") is True


def test_update_tasks_chunks_51_changed_cards_by_50(tmp_path):
    db = make_db(tmp_path)
    total = 51
    for index in range(total):
        add_task(db, f"c{index:03d}", f"Title {index}", created_at=100 + index)
    mcp = FakeMcp()
    run_sync(tmp_path, mcp, db)
    for index in range(total):
        set_task_fields(db, f"c{index:03d}", title=f"Changed {index}")
    overrides = {
        "max_tasks_per_tick": 100,
        "write_calls_per_minute": 500,
        "daily_item_limit": 5000,
        "max_items_per_call": 50,
    }
    summary = run_sync(tmp_path, mcp, db, cfg_overrides=overrides)
    calls = mcp.tool_calls("update_tasks")
    assert [len(call["items"]) for call in calls] == [50, 1]
    assert summary["updated"] == 51
    assert summary["pending"] == 0
    updated_ids = {item["id"] for call in calls for item in call["items"]}
    assert len(updated_ids) == 51
    state = load_state(tmp_path)
    for index in range(total):
        entry = state["tasks"][f"default:c{index:03d}"]
        assert mcp.tasks[entry["ot_id"]]["title"] == f"Changed {index}"
        assert entry["hsnap"]["title"] == f"Changed {index}"
        assert entry["snap"]["title"] == f"Changed {index}"


def test_update_item_failure_marks_pending_backoff_and_retries(tmp_path):
    db, mcp, ot_id = seed_synced_card(tmp_path)
    old_title = mcp.tasks[ot_id]["title"]
    old_entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    set_task_fields(db, "t_abc", title="Retry title")
    mcp.fail_update_ids.add(ot_id)
    before = time.time()
    summary = run_sync(tmp_path, mcp, db, cfg_overrides={"retry_backoff_seconds": 15})
    after = time.time()
    assert summary["updated"] == 0
    assert summary["pending"] == 1
    assert len(mcp.tool_calls("update_tasks")) == 1
    assert mcp.tasks[ot_id]["title"] == old_title
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert entry["pending"] is True
    assert entry["attempts"] == 1
    assert before + 14 <= entry["next_retry_at"] <= after + 16
    assert "update rejected" in entry["last_error"]
    assert entry["hsnap"]["title"] == old_entry["hsnap"]["title"]
    assert entry["snap"] == old_entry["snap"]
    summary2 = run_sync(tmp_path, mcp, db, cfg_overrides={"retry_backoff_seconds": 15})
    assert summary2["updated"] == 0
    assert len(mcp.tool_calls("update_tasks")) == 1
    state = load_state(tmp_path)
    state["tasks"]["default:t_abc"]["next_retry_at"] = 0
    (tmp_path / "state.json").write_text(json.dumps(state), "utf-8")
    mcp.fail_update_ids.clear()
    summary3 = run_sync(tmp_path, mcp, db, cfg_overrides={"retry_backoff_seconds": 15})
    assert summary3["updated"] == 1
    assert summary3["pending"] == 0
    calls = mcp.tool_calls("update_tasks")
    assert len(calls) == 2
    assert calls[-1]["items"] == [{"id": ot_id, "title": "Retry title"}]
    assert mcp.tasks[ot_id]["title"] == "Retry title"
    entry3 = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert entry3["pending"] is False
    assert "last_error" not in entry3
    assert "attempts" not in entry3
    assert "next_retry_at" not in entry3
    assert entry3["hsnap"]["title"] == "Retry title"
    assert entry3["snap"]["title"] == "Retry title"


def test_update_section_not_found_keeps_pending_not_gone(tmp_path):
    db, mcp, ot_id = seed_synced_card(tmp_path)
    set_task_fields(db, "t_abc", title="Changed")
    mcp.fail_tools["update_tasks"] = sync.McpError(
        "section Todo not found", code="not_found", payload={"error": "not_found"}
    )
    summary = run_sync(tmp_path, mcp, db)
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert summary["gone"] == 0
    assert summary["pending"] == 1
    assert entry["pending"] is True
    assert not entry.get("gone")
    assert "not found" in entry["last_error"].lower()


def test_update_generic_503_keeps_pending(tmp_path):
    db, mcp, ot_id = seed_synced_card(tmp_path)
    set_task_fields(db, "t_abc", title="Changed")
    mcp.fail_tools["update_tasks"] = sync.McpError("HTTP 503", code=503)
    summary = run_sync(tmp_path, mcp, db)
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert summary["gone"] == 0
    assert summary["pending"] == 1
    assert entry["pending"] is True
    assert not entry.get("gone")
    assert "503" in entry["last_error"]


def test_update_task_absent_marks_gone(tmp_path):
    db, mcp, ot_id = seed_synced_card(tmp_path)
    mcp.delete_task(ot_id)
    set_task_fields(db, "t_abc", title="Changed")
    summary = run_sync(tmp_path, mcp, db)
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert summary["gone"] == 1
    assert summary["pending"] == 0
    assert entry["gone"] is True
    assert entry["pending"] is False
    assert "last_error" not in entry


def test_completed_and_gone_cards_are_not_updated(tmp_path):
    done_dir = tmp_path / "done"
    done_dir.mkdir()
    db_done = make_db(done_dir)
    add_task(db_done, "t_done", "Done old", status="done")
    mcp_done = FakeMcp()
    run_sync(done_dir, mcp_done, db_done)
    ot_done = load_state(done_dir)["tasks"]["default:t_done"]["ot_id"]
    set_task_fields(db_done, "t_done", title="Done new")
    summary_done = run_sync(done_dir, mcp_done, db_done)
    assert summary_done["updated"] == 0
    assert mcp_done.tool_calls("update_tasks") == []
    assert mcp_done.tasks[ot_done]["title"] == "Done old"

    gone_dir = tmp_path / "gone"
    gone_dir.mkdir()
    db_gone = make_db(gone_dir)
    add_task(db_gone, "t_gone", "Gone card", status="todo")
    mcp_gone = FakeMcp()
    run_sync(gone_dir, mcp_gone, db_gone)
    ot_gone = load_state(gone_dir)["tasks"]["default:t_gone"]["ot_id"]
    mcp_gone.delete_task(ot_gone)
    set_task_fields(db_gone, "t_gone", status="running")
    summary_gone = run_sync(gone_dir, mcp_gone, db_gone)
    assert summary_gone["gone"] == 1
    assert load_state(gone_dir)["tasks"]["default:t_gone"]["gone"] is True
    set_task_fields(db_gone, "t_gone", title="Changed after gone")
    summary_gone2 = run_sync(gone_dir, mcp_gone, db_gone)
    assert summary_gone2["updated"] == 0
    assert mcp_gone.tool_calls("update_tasks") == []
    assert summary_gone2["created"] == 1
    assert (
        mcp_gone.tool_calls("create_tasks")[-1]["items"][0]["title"]
        == "Changed after gone"
    )


def test_priority_mapping_round_trips_and_edges():
    for hermes_priority in (0, 1, 2, 3):
        ot_priority = sync.hermes_priority_to_ot(hermes_priority)
        assert ot_priority == {0: 4, 1: 3, 2: 2, 3: 1}[hermes_priority]
        assert sync.ot_priority_to_hermes(ot_priority) == hermes_priority
    for ot_priority in (1, 2, 3, 4):
        hermes_priority = sync.ot_priority_to_hermes(ot_priority)
        assert sync.hermes_priority_to_ot(hermes_priority) == ot_priority
    assert sync.hermes_priority_to_ot(4) == 1
    assert sync.hermes_priority_to_ot(99) == 1
    assert sync.hermes_priority_to_ot(-1) == 4
    assert sync.hermes_priority_to_ot(None) == 4
    assert sync.hermes_priority_to_ot("bad") == 4
    assert sync.hermes_priority_to_ot("2") == 2
    assert sync.ot_priority_to_hermes(0) == 0
    assert sync.ot_priority_to_hermes(5) == 0
    assert sync.ot_priority_to_hermes("bad") == 0
    assert sync.ot_priority_to_hermes(None) == 0


# --------------------------------------------------------------------------
# v0.4.0 part 1 review fixes: legacy snapshot seeding, bootstrap resilience,
# creation backoff, separate warn flags


def test_legacy_entry_seeds_snapshots_without_update_then_content_edit_updates(
    tmp_path,
):
    db, mcp, ot_id = seed_synced_card(tmp_path)
    state = load_state(tmp_path)
    entry = state["tasks"]["default:t_abc"]
    assert isinstance(entry["snap"], dict)
    assert isinstance(entry["hsnap"], dict)
    entry.pop("snap")
    entry.pop("hsnap")
    (tmp_path / "state.json").write_text(json.dumps(state), "utf-8")

    summary = run_sync(tmp_path, mcp, db)
    assert summary["created"] == 0
    assert summary["updated"] == 0
    assert summary["skipped"] == 1
    assert mcp.tool_calls("update_tasks") == []
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    card = [c for c in sync.read_cards(db) if c["id"] == "t_abc"][0]
    assert entry["hsnap"] == sync.hermes_snapshot(card, TOKEN)
    assert entry["snap"] == sync.ot_snapshot(card, TOKEN, "AgentA")
    assert entry["snap"]["title"] == "Card"
    assert entry["hsnap"]["title"] == "Card"

    set_task_fields(
        db,
        "t_abc",
        title="Edited title",
        body="Edited body",
        priority=3,
        assignee="agent_b",
    )
    summary2 = run_sync(tmp_path, mcp, db)
    calls = mcp.tool_calls("update_tasks")
    assert len(calls) == 1
    assert calls[0]["items"] == [
        {
            "id": ot_id,
            "title": "Edited title",
            "description": "Edited body\n\nHermes card t_abc",
            "priority": 1,
            "assignee": "AgentB",
        }
    ]
    assert summary2["updated"] == 1


def test_legacy_entry_scoped_reconcile_seeds_snapshots(tmp_path):
    db, mcp, ot_id = seed_synced_card(tmp_path)
    state = load_state(tmp_path)
    entry = state["tasks"]["default:t_abc"]
    entry.pop("snap")
    entry.pop("hsnap")
    (tmp_path / "state.json").write_text(json.dumps(state), "utf-8")

    summary = run_sync(tmp_path, mcp, db, task_id="t_abc")
    assert summary["updated"] == 0
    assert summary["skipped"] == 1
    assert mcp.tool_calls("update_tasks") == []
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    card = [c for c in sync.read_cards(db) if c["id"] == "t_abc"][0]
    assert entry["hsnap"] == sync.hermes_snapshot(card, TOKEN)
    assert entry["snap"] == sync.ot_snapshot(card, TOKEN, "AgentA")


def test_bootstrap_per_item_failure_does_not_stall_other_cards(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t1", "One", status="todo", created_at=100)
    add_task(db, "t2", "Two", status="todo", created_at=200)
    mcp = FakeMcp()
    mcp.fail_create_titles.add("One")
    overrides = {"retry_backoff_seconds": 15}

    summary = run_sync(tmp_path, mcp, db, cfg_overrides=overrides)
    assert summary["created"] == 1
    assert summary["pending"] == 1
    state = load_state(tmp_path)
    assert not (state["meta"].get("bootstrap") or {}).get("done")
    assert state["tasks"]["default:t1"]["ot_id"] is None
    assert state["tasks"]["default:t1"]["pending"] is True
    t2_ot = state["tasks"]["default:t2"]["ot_id"]
    assert t2_ot
    assert state["tasks"]["default:t2"]["pending"] is False
    assert len(mcp.tasks) == 1

    # t2 keeps syncing while bootstrap is waiting on t1's backoff
    set_status(db, "t2", "running")
    summary2 = run_sync(tmp_path, mcp, db, cfg_overrides=overrides)
    assert summary2["moved"] == 1
    assert summary2["created"] == 0
    assert summary2["pending"] == 0
    state2 = load_state(tmp_path)
    assert not (state2["meta"].get("bootstrap") or {}).get("done")
    assert state2["tasks"]["default:t2"]["section"] == "Running"
    assert state2["tasks"]["default:t2"]["last_status"] == "running"
    assert mcp.section_name(t2_ot) == "Running"
    assert len(mcp.tasks) == 1
    assert len(mcp.tool_calls("create_tasks")) == 1

    state2["tasks"]["default:t1"]["next_retry_at"] = 0
    (tmp_path / "state.json").write_text(json.dumps(state2), "utf-8")
    mcp.fail_create_titles.clear()
    summary3 = run_sync(tmp_path, mcp, db, cfg_overrides=overrides)
    assert summary3["created"] == 1
    assert summary3["pending"] == 0
    assert summary3["moved"] == 0
    state3 = load_state(tmp_path)
    assert state3["meta"]["bootstrap"]["done"] is True
    assert state3["meta"]["bootstrap"]["cards"] == 2
    assert state3["tasks"]["default:t1"]["ot_id"]
    assert state3["tasks"]["default:t1"]["pending"] is False
    assert state3["tasks"]["default:t2"]["ot_id"] == t2_ot
    assert len(mcp.tasks) == 2
    assert [len(c["items"]) for c in mcp.tool_calls("create_tasks")] == [2, 1]


def test_failed_create_sections_backoff_not_retried_each_tick(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc", status="todo")
    mcp = FakeMcp()
    mcp.section_ids = {
        name: sid for name, sid in DEFAULT_SECTION_IDS.items() if name != "Todo"
    }
    mcp.tool_names = ["create_sections"]
    mcp.fail_create_sections = sync.McpError("HTTP 503", code=503)
    overrides = {"retry_backoff_seconds": 15}
    before = int(time.time())
    summary = run_sync(tmp_path, mcp, db, cfg_overrides=overrides)
    after = int(time.time())
    assert summary["created"] == 1
    assert summary["pending"] == 0
    assert len(mcp.tool_calls("create_sections")) == 1
    state = load_state(tmp_path)
    attempt = state["meta"]["create_sections_attempt_at"]
    assert isinstance(attempt, int)
    assert before <= attempt <= after
    assert state["meta"]["warned"].get("create_sections_failed")
    assert state["meta"]["warned"].get("missing_sections")
    log1 = (tmp_path / "sync.log").read_text("utf-8")
    assert log1.count("create_sections failed") == 1
    assert log1.count("is missing sections") == 1

    summary2 = run_sync(tmp_path, mcp, db, cfg_overrides=overrides)
    summary3 = run_sync(tmp_path, mcp, db, cfg_overrides=overrides)
    assert summary2["created"] == 0
    assert summary3["created"] == 0
    assert len(mcp.tool_calls("create_sections")) == 1
    state = load_state(tmp_path)
    assert state["meta"]["create_sections_attempt_at"] == attempt
    log2 = (tmp_path / "sync.log").read_text("utf-8")
    assert log2.count("create_sections failed") == 1
    assert log2.count("is missing sections") == 1

    # once the backoff elapsed, create_sections is retried and succeeds
    state["meta"]["create_sections_attempt_at"] = int(time.time()) - 100
    (tmp_path / "state.json").write_text(json.dumps(state), "utf-8")
    mcp.fail_create_sections = None
    summary4 = run_sync(tmp_path, mcp, db, cfg_overrides=overrides)
    assert len(mcp.tool_calls("create_sections")) == 2
    state4 = load_state(tmp_path)
    assert "create_sections_attempt_at" not in state4["meta"]
    assert "Todo" in state4["project"]["sections"]
    assert state4["tasks"]["default:t_abc"]["section"] == "Todo"
    assert summary4["moved"] == 1


def test_failed_create_project_backoff_not_retried_each_tick(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc", status="todo")
    mcp = FakeMcp()
    mcp.project_present = False
    mcp.tool_names = ["create_project", "create_sections"]
    mcp.fail_create_project = sync.McpError("HTTP 503", code=503)
    overrides = {"retry_backoff_seconds": 15}
    before = int(time.time())
    summary = run_sync(tmp_path, mcp, db, cfg_overrides=overrides)
    after = int(time.time())
    assert summary["created"] == 0
    assert summary["pending"] == 0
    assert summary["errors"] == []
    assert len(mcp.tool_calls("create_project")) == 1
    assert mcp.tool_calls("create_sections") == []
    state = load_state(tmp_path)
    attempt = state["meta"]["create_project_attempt_at"]
    assert isinstance(attempt, int)
    assert before <= attempt <= after
    assert state["meta"]["warned"].get("create_project_failed")
    assert state["meta"]["warned"].get("missing_project")
    assert not state["meta"]["warned"].get("missing_sections")
    log1 = (tmp_path / "sync.log").read_text("utf-8")
    assert log1.count("create_project failed") == 1
    assert log1.count("not found") == 1

    for _ in range(2):
        summary_next = run_sync(tmp_path, mcp, db, cfg_overrides=overrides)
        assert summary_next["created"] == 0
        assert summary_next["errors"] == []
    assert len(mcp.tool_calls("create_project")) == 1
    assert load_state(tmp_path)["meta"]["create_project_attempt_at"] == attempt
    log2 = (tmp_path / "sync.log").read_text("utf-8")
    assert log2.count("create_project failed") == 1
    assert log2.count("not found") == 1

    state = load_state(tmp_path)
    state["meta"]["create_project_attempt_at"] = int(time.time()) - 100
    (tmp_path / "state.json").write_text(json.dumps(state), "utf-8")
    mcp.fail_create_project = None
    summary4 = run_sync(tmp_path, mcp, db, cfg_overrides=overrides)
    assert len(mcp.tool_calls("create_project")) == 2
    state4 = load_state(tmp_path)
    assert state4["project"]["id"] == PROJECT_ID
    assert "create_project_attempt_at" not in state4["meta"]
    assert summary4["created"] == 1


def test_missing_project_then_missing_sections_warn_separately(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc", status="todo")
    mcp = FakeMcp()
    mcp.project_present = False
    mcp.tool_names = []
    summary1 = run_sync(tmp_path, mcp, db)
    assert summary1["created"] == 0
    state1 = load_state(tmp_path)
    assert state1["meta"]["warned"].get("missing_project")
    assert not state1["meta"]["warned"].get("missing_sections")
    log1 = (tmp_path / "sync.log").read_text("utf-8")
    assert log1.count("not found") == 1
    assert "is missing sections" not in log1

    mcp.project_present = True
    mcp.section_ids = {
        name: sid for name, sid in DEFAULT_SECTION_IDS.items() if name != "Todo"
    }
    summary2 = run_sync(tmp_path, mcp, db)
    assert summary2["created"] == 1
    assert summary2["pending"] == 0
    assert summary2["errors"] == []
    state2 = load_state(tmp_path)
    warned = state2["meta"]["warned"]
    assert warned.get("missing_project")
    assert warned.get("missing_sections")
    log2 = (tmp_path / "sync.log").read_text("utf-8")
    assert log2.count("not found") == 1
    assert log2.count("is missing sections") == 1

    run_sync(tmp_path, mcp, db)
    log3 = (tmp_path / "sync.log").read_text("utf-8")
    assert log3.count("not found") == 1
    assert log3.count("is missing sections") == 1


@pytest.mark.parametrize(
    "field,value",
    [
        ("body", "Changed body after gone"),
        ("priority", 3),
        ("assignee", "agent_b"),
    ],
)
def test_gone_entry_recreated_on_body_priority_assignee_edit(tmp_path, field, value):
    db, mcp, ot_id = seed_synced_card(tmp_path)
    mcp.delete_task(ot_id)
    set_status(db, "t_abc", "running")
    summary = run_sync(tmp_path, mcp, db)
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert summary["gone"] == 1
    assert entry["gone"] is True
    assert isinstance(entry.get("hsnap"), dict)

    set_task_fields(db, "t_abc", **{field: value})
    summary2 = run_sync(tmp_path, mcp, db)
    state2 = load_state(tmp_path)
    entry2 = state2["tasks"]["default:t_abc"]
    assert summary2["created"] == 1
    assert summary2["gone"] == 0
    assert not entry2.get("gone")
    assert entry2["ot_id"] != ot_id
    new_task = mcp.tasks[entry2["ot_id"]]
    if field == "body":
        assert value in new_task["description"]
    elif field == "priority":
        assert new_task["priority"] == sync.hermes_priority_to_ot(value)
    else:
        assert new_task["assignee"] == "AgentB"


@pytest.mark.parametrize(
    "field,value",
    [
        ("body", "Changed body after legacy gone"),
        ("priority", 3),
        ("assignee", "agent_b"),
    ],
)
def test_legacy_gone_entry_without_hsnap_seeds_then_edit_recreates(
    tmp_path, field, value
):
    db, mcp, ot_id = seed_synced_card(tmp_path)
    mcp.delete_task(ot_id)
    state = load_state(tmp_path)
    entry = state["tasks"]["default:t_abc"]
    # pre-0.4.0 gone entry: mapped ot_id, marked gone, no snapshots recorded
    entry.pop("snap", None)
    entry.pop("hsnap", None)
    entry["gone"] = True
    entry["gone_at"] = int(time.time())
    entry["gone_status"] = "todo"
    entry["gone_title"] = "Card"
    entry["pending"] = False
    (tmp_path / "state.json").write_text(json.dumps(state), "utf-8")

    # seeding snapshots for a gone entry must not update or recreate anything
    summary = run_sync(tmp_path, mcp, db)
    assert summary["created"] == 0
    assert summary["updated"] == 0
    assert summary["gone"] == 0
    assert mcp.tool_calls("update_tasks") == []
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    card = [c for c in sync.read_cards(db) if c["id"] == "t_abc"][0]
    assert entry["hsnap"] == sync.hermes_snapshot(card, TOKEN)
    assert entry["snap"] == sync.ot_snapshot(card, TOKEN, "AgentA")
    assert entry["gone"] is True
    assert entry["ot_id"] == ot_id

    # a later content edit is detected via the seeded hsnap and recreates
    set_task_fields(db, "t_abc", **{field: value})
    summary2 = run_sync(tmp_path, mcp, db)
    entry2 = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert summary2["created"] == 1
    assert summary2["gone"] == 0
    assert not entry2.get("gone")
    assert entry2["ot_id"] and entry2["ot_id"] != ot_id
    new_task = mcp.tasks[entry2["ot_id"]]
    if field == "body":
        assert value in new_task["description"]
    elif field == "priority":
        assert new_task["priority"] == sync.hermes_priority_to_ot(value)
    else:
        assert new_task["assignee"] == "AgentB"


def test_bootstrap_completion_chunk_persists_entries_and_resumes_after_failure(
    tmp_path,
):
    db = make_db(tmp_path)
    add_task(db, "c1", "One", status="done", created_at=100)
    add_task(db, "c2", "Two", status="done", created_at=200)
    add_task(db, "c3", "Three", status="done", created_at=300)
    mcp = FakeMcp()
    orig_call_tool = mcp.call_tool
    complete_calls = 0

    def wrapped(name, arguments):
        nonlocal complete_calls
        if name == "complete_tasks":
            complete_calls += 1
            if complete_calls == 2:
                raise sync.McpError("HTTP 503", code=503)
        return orig_call_tool(name, arguments)

    mcp.call_tool = wrapped
    overrides = {"max_items_per_call": 2, "reverse_sync": False}
    summary = run_sync(tmp_path, mcp, db, cfg_overrides=overrides)
    assert summary["created"] == 3
    assert summary["completed"] == 2
    assert summary["pending"] == 1
    assert summary["errors"] == ["HTTP 503"]
    state = load_state(tmp_path)
    assert not (state["meta"].get("bootstrap") or {}).get("done")
    # save=False finalize still persisted the first completed chunk
    for tid in ("c1", "c2"):
        entry = state["tasks"][f"default:{tid}"]
        assert entry["completed"] is True
        assert entry["ot_id"]
        assert isinstance(entry["snap"], dict)
        assert isinstance(entry["hsnap"], dict)
        assert entry["pending"] is False
        assert mcp.tasks[entry["ot_id"]]["completed"] is True
    c3 = state["tasks"]["default:c3"]
    assert c3["ot_id"]
    assert c3.get("completed") is not True
    assert c3["pending"] is True
    assert mcp.tasks[c3["ot_id"]]["completed"] is False
    create_before = len(mcp.tool_calls("create_tasks"))

    summary2 = run_sync(tmp_path, mcp, db, cfg_overrides=overrides)
    assert summary2["created"] == 0
    assert summary2["completed"] == 1
    assert summary2["pending"] == 0
    assert summary2["errors"] == []
    state2 = load_state(tmp_path)
    assert state2["meta"]["bootstrap"]["done"] is True
    assert state2["meta"]["bootstrap"]["cards"] == 3
    assert len(mcp.tool_calls("create_tasks")) == create_before
    completes = mcp.tool_calls("complete_tasks")
    assert completes[-1]["ids"] == [c3["ot_id"]]
    for tid in ("c1", "c2", "c3"):
        entry = state2["tasks"][f"default:{tid}"]
        assert entry["completed"] is True
        assert entry["pending"] is False
        assert mcp.tasks[entry["ot_id"]]["completed"] is True
    assert len(mcp.tasks) == 3


def test_bootstrap_completion_failure_retried_with_reverse_sync_enabled(tmp_path):
    """Regression: a failed bootstrap completion must be retried on the next
    tick even when reverse_sync is enabled.

    Reproduces a real bug: after the failed complete_tasks item on tick 1,
    reverse_pass marks the already-done Hermes card rev_done ("hermes_done").
    On tick 2 _bootstrap skips completion for that entry because of rev_done
    and reports bootstrap done while the OpenTodo task stays uncompleted.
    """
    db = make_db(tmp_path)
    add_task(db, "c1", "One", status="done", created_at=100)
    add_task(db, "c2", "Two", status="done", created_at=200)
    add_task(db, "c3", "Three", status="done", created_at=300)
    mcp = FakeMcp()
    orig_call_tool = mcp.call_tool
    complete_calls = 0

    def wrapped(name, arguments):
        nonlocal complete_calls
        if name == "complete_tasks":
            complete_calls += 1
            if complete_calls == 2:
                raise sync.McpError("HTTP 503", code=503)
        return orig_call_tool(name, arguments)

    mcp.call_tool = wrapped
    overrides = {"max_items_per_call": 2}
    summary = run_sync(tmp_path, mcp, db, cfg_overrides=overrides)
    assert summary["created"] == 3
    assert summary["completed"] == 2
    assert summary["pending"] == 1
    state = load_state(tmp_path)
    assert not (state["meta"].get("bootstrap") or {}).get("done")
    c3 = state["tasks"]["default:c3"]
    assert c3["pending"] is True
    assert mcp.tasks[c3["ot_id"]]["completed"] is False

    summary2 = run_sync(tmp_path, mcp, db, cfg_overrides=overrides)
    state2 = load_state(tmp_path)
    c3_after = state2["tasks"]["default:c3"]
    assert summary2["completed"] == 1
    assert summary2["pending"] == 0
    assert c3_after["completed"] is True
    assert mcp.tasks[c3_after["ot_id"]]["completed"] is True
    assert state2["meta"]["bootstrap"]["done"] is True


# --------------------------------------------------------------------------
# v0.4.0 part 2: OpenTodo -> Hermes sync


# ---- A) create OT -> Hermes


def test_ot_create_mirrors_new_opentodo_task(tmp_path, monkeypatch):
    db = make_db(tmp_path)
    mcp = FakeMcp()
    seed_ot_task(
        mcp,
        "ot-100",
        "Do the OT thing",
        description="Full OT description",
        section_id=READY_ID,
        assignee="MyAgent",
        priority=1,
    )
    api = install_kanban_api(monkeypatch, db)
    summary = run_sync(tmp_path, mcp, db)
    assert summary["ot_created"] == 1
    creates = api.tool_calls("create_task")
    assert len(creates) == 1
    call = creates[0]
    assert call["title"] == "Do the OT thing"
    assert call["body"] == "Full OT description"
    assert call["assignee"] == "default"
    assert call["created_by"] == "opentodo"
    assert call["priority"] == sync.ot_priority_to_hermes(1) == 3
    assert call["initial_status"] == "ready"
    assert call["idempotency_key"] == "opentodo:ot-100"
    assert call["workspace_kind"] == "scratch"
    assert call["board"] == "default"
    state = load_state(tmp_path)
    assert state["meta"]["migrations"]["v040_ot_backfill"] is True
    entry = state["tasks"]["default:hcard-1"]
    assert entry["origin"] == "opentodo"
    assert entry["ot_id"] == "ot-100"
    assert entry["status"] == "ready"
    assert entry["last_status"] == "ready"
    assert entry["section"] == "Ready"
    assert entry["assignee"] == "MyAgent"
    assert entry["snap"] == {
        "title": "Do the OT thing",
        "description": "Full OT description",
        "priority": 1,
        "assignee": "MyAgent",
    }
    assert entry["hsnap"] == {
        "title": "Do the OT thing",
        "body": "Full OT description",
        "priority": 3,
        "assignee": "default",
    }
    assert entry["seen"] == ["status:ready"]
    assert entry["last_comment_id"] == 0
    assert entry["ot_comment_watermark"] == 0
    assert isinstance(entry["synced_at"], int)
    assert task_status(db, "hcard-1") == "ready"
    # forward pass does not create a duplicate OT task
    assert mcp.tool_calls("create_tasks") == []
    assert len(mcp.tasks) == 1
    # rerun is idempotent
    summary2 = run_sync(tmp_path, mcp, db)
    assert summary2["ot_created"] == 0
    assert len(api.tool_calls("create_task")) == 1
    assert len(mcp.tasks) == 1
    assert load_state(tmp_path)["tasks"]["default:hcard-1"] == entry


def test_ot_create_fallback_body_truncation_and_casefold_assignee(
    tmp_path, monkeypatch
):
    db = make_db(tmp_path)
    mcp = FakeMcp()
    seed_ot_task(
        mcp,
        "ot-101",
        "Long title " * 60,
        description="",
        section_id=READY_ID,
        assignee="agenta",
        priority=4,
    )
    api = install_kanban_api(monkeypatch, db)
    summary = run_sync(tmp_path, mcp, db)
    assert summary["ot_created"] == 1
    call = api.tool_calls("create_task")[0]
    assert call["assignee"] == "agent_a"
    assert call["priority"] == sync.ot_priority_to_hermes(4) == 0
    assert len(call["title"]) == 500
    assert call["body"] == ("Created in OpenTodo (task ot-101). No description.")


def test_ot_create_skips_unassigned_footer_and_unmapped_tasks(tmp_path, monkeypatch):
    db = make_db(tmp_path)
    mcp = FakeMcp()
    seed_ot_task(mcp, "ot-none", "No assignee", assignee=None)
    seed_ot_task(mcp, "ot-foot", "Footer task", description="Body\n\nHermes card t_abc")
    seed_ot_task(mcp, "ot-unmapped", "Guest task", assignee="Guest")
    api = install_kanban_api(monkeypatch, db)
    summary = run_sync(tmp_path, mcp, db)
    assert summary["ot_created"] == 0
    assert api.tool_calls("create_task") == []
    assert summary["errors"] == []
    state = load_state(tmp_path)
    assert state["tasks"] == {}
    assert state.get("ot_tasks") == {}


def test_ot_create_failure_pending_backoff_and_retry(tmp_path, monkeypatch):
    db = make_db(tmp_path)
    mcp = FakeMcp()
    seed_ot_task(mcp, "ot-fail", "Retry me", assignee="MyAgent")
    api = install_kanban_api(monkeypatch, db)
    api.fail_create = RuntimeError("create boom")
    clock = [1_800_000_000.0]
    monkeypatch.setattr(sync.time, "time", lambda: clock[0])
    overrides = {"retry_backoff_seconds": 30}
    summary = run_sync(tmp_path, mcp, db, cfg_overrides=overrides)
    assert summary["ot_created"] == 0
    assert len(api.tool_calls("create_task")) == 1
    state = load_state(tmp_path)
    pending = state["ot_tasks"]["ot-fail"]
    assert pending["pending"] is True
    assert pending["attempts"] == 1
    assert pending["next_retry_at"] == clock[0] + 30
    assert "create boom" in pending["last_error"]
    # still in backoff: no hot retry loop
    summary = run_sync(tmp_path, mcp, db, cfg_overrides=overrides)
    assert summary["ot_created"] == 0
    assert len(api.tool_calls("create_task")) == 1
    assert load_state(tmp_path)["ot_tasks"]["ot-fail"]["attempts"] == 1
    # due again: retries and succeeds
    clock[0] += 31
    summary = run_sync(tmp_path, mcp, db, cfg_overrides=overrides)
    assert summary["ot_created"] == 1
    assert len(api.tool_calls("create_task")) == 2
    state = load_state(tmp_path)
    assert "ot-fail" not in state["ot_tasks"]
    assert state["tasks"]["default:hcard-1"]["origin"] == "opentodo"


# ---- A2) one-time backfill of completed OpenTodo tasks


def test_ot_backfill_completed_task_creates_and_completes_card_once(
    tmp_path, monkeypatch
):
    db = make_db(tmp_path)
    mcp = FakeMcp()
    seed_ot_task(
        mcp,
        "ot-done",
        "Done in OT",
        description="Completed work",
        section_id=DONE_ID,
        assignee="MyAgent",
        completed=True,
        completed_at="2026-12-21T13:54:29Z",
    )
    seed_ot_task(
        mcp,
        "ot-done-none",
        "Done unassigned",
        assignee=None,
        section_id=DONE_ID,
        completed=True,
        completed_at="2026-12-21T13:54:29Z",
    )
    seed_ot_task(
        mcp,
        "ot-done-foot",
        "Done with footer",
        assignee="MyAgent",
        description="Done\n\nHermes card t_xyz",
        section_id=DONE_ID,
        completed=True,
        completed_at="2026-12-21T13:54:29Z",
    )
    api = install_kanban_api(monkeypatch, db)
    completer = FakeCompleter(db)
    summary = run_sync(tmp_path, mcp, db, complete_card=completer)
    assert summary["ot_created"] == 1
    creates = api.tool_calls("create_task")
    assert len(creates) == 1
    assert creates[0]["idempotency_key"] == "opentodo:ot-done"
    assert creates[0]["initial_status"] == "ready"
    assert len(completer.calls) == 1
    call = completer.calls[0]
    assert call["task_id"] == "hcard-1"
    assert call["result"] == (
        "Completed in OpenTodo by Mohamed (mirrored task ot-done, 2026-12-21T13:54:29Z)"
    )
    assert call["metadata"] == {
        "reverse_sync": True,
        "source": sync.PLUGIN_NAME,
        "opentodo_task_id": "ot-done",
        "opentodo_completed_at": "2026-12-21T13:54:29Z",
    }
    state = load_state(tmp_path)
    assert state["meta"]["migrations"]["v040_ot_backfill"] is True
    entry = state["tasks"]["default:hcard-1"]
    assert entry["completed"] is True
    assert entry["rev_done_reason"] == "reverse_completed"
    assert entry["status"] == "done"
    assert entry["last_status"] == "done"
    assert entry["section"] == "Done"
    assert entry["seen"] == ["status:done"]
    assert task_status(db, "hcard-1") == "done"
    assert len(state["tasks"]) == 1
    assert "ot-done" not in state["ot_tasks"]
    # rerun is a no-op
    summary2 = run_sync(tmp_path, mcp, db, complete_card=completer)
    assert summary2["ot_created"] == 0
    assert summary2["reverse_completed"] == 0
    assert len(api.tool_calls("create_task")) == 1
    assert len(completer.calls) == 1
    assert load_state(tmp_path)["tasks"]["default:hcard-1"] == entry


def test_ot_backfill_completion_failure_retries_without_duplicate_create(
    tmp_path, monkeypatch
):
    db = make_db(tmp_path)
    mcp = FakeMcp()
    seed_ot_task(
        mcp,
        "ot-done",
        "Done in OT",
        description="Completed work",
        section_id=DONE_ID,
        assignee="MyAgent",
        completed=True,
        completed_at="2026-12-21T13:54:29Z",
    )
    api = install_kanban_api(monkeypatch, db)
    completer = FakeCompleter(db, allow=False)
    summary = run_sync(tmp_path, mcp, db, complete_card=completer)
    assert summary["ot_created"] == 1
    assert len(api.tool_calls("create_task")) == 1
    assert len(completer.calls) >= 1
    state = load_state(tmp_path)
    assert not (state["meta"].get("migrations") or {}).get("v040_ot_backfill")
    assert state["ot_tasks"]["ot-done"]["pending"] is True
    entry = state["tasks"]["default:hcard-1"]
    assert entry.get("rev_done") is None
    assert entry.get("completed") is not True
    # retry next tick completes the same card, no second create_task
    completer.allow = True
    summary2 = run_sync(tmp_path, mcp, db, complete_card=completer)
    assert len(api.tool_calls("create_task")) == 1
    assert summary2["ot_created"] == 0
    state2 = load_state(tmp_path)
    assert state2["meta"]["migrations"]["v040_ot_backfill"] is True
    assert "ot-done" not in state2["ot_tasks"]
    entry2 = state2["tasks"]["default:hcard-1"]
    assert entry2["completed"] is True
    assert entry2["rev_done_reason"] == "reverse_completed"
    assert task_status(db, "hcard-1") == "done"


# ---- B) three-way merge matrix


def test_ot_edit_merge_applies_ot_only_changes(tmp_path, monkeypatch):
    db, mcp, api, ot_id = seed_mapped_card(tmp_path, monkeypatch)
    assert ot_id == "ot-1"
    mcp.tasks[ot_id].update(
        {
            "title": "OT new title",
            "description": "OT new description",
            "priority": 1,
            "assignee": "AgentB",
        }
    )
    summary = run_sync(tmp_path, mcp, db)
    assert summary["ot_updated"] == 1
    edits = api.tool_calls("edit_task")
    assert len(edits) == 1
    assert edits[0] == {
        "task_id": "t_abc",
        "title": "OT new title",
        "body": "OT new description",
        "priority": sync.ot_priority_to_hermes(1),
    }
    assert api.tool_calls("reassign_task") == [
        {"task_id": "t_abc", "profile": "agent_b"}
    ]
    assert task_status(db, "t_abc") == "ready"
    conn = sqlite3.connect(db)
    row = conn.execute(
        "SELECT title, body, priority, assignee FROM tasks WHERE id = 't_abc'"
    ).fetchone()
    conn.close()
    assert row == ("OT new title", "OT new description", 3, "agent_b")
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert entry["snap"] == {
        "title": "OT new title",
        "description": "OT new description",
        "priority": 1,
        "assignee": "AgentB",
    }
    assert entry["hsnap"] == {
        "title": "OT new title",
        "body": "OT new description",
        "priority": 3,
        "assignee": "agent_b",
    }
    assert entry["title"] == "OT new title"
    assert entry["assignee"] == "AgentB"
    # rerun: no duplicate writes
    summary2 = run_sync(tmp_path, mcp, db)
    assert summary2["ot_updated"] == 0
    assert len(api.tool_calls("edit_task")) == 1
    assert len(api.tool_calls("reassign_task")) == 1


def test_ot_merge_strips_hermes_footer_from_ot_description_edit(tmp_path, monkeypatch):
    db, mcp, api, ot_id = seed_mapped_card(tmp_path, monkeypatch)
    mcp.tasks[ot_id]["description"] = "Clean body\n\nHermes card t_abc"
    summary = run_sync(tmp_path, mcp, db)
    assert summary["ot_updated"] == 1
    edits = api.tool_calls("edit_task")
    assert len(edits) == 1
    assert edits[0] == {"task_id": "t_abc", "body": "Clean body"}
    conn = sqlite3.connect(db)
    body = conn.execute("SELECT body FROM tasks WHERE id = 't_abc'").fetchone()[0]
    conn.close()
    assert body == "Clean body"
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert entry["hsnap"]["body"] == "Clean body"
    summary2 = run_sync(tmp_path, mcp, db)
    assert summary2["ot_updated"] == 0
    assert len(api.tool_calls("edit_task")) == 1


def test_ot_merge_does_not_write_hermes_on_hermes_only_change(tmp_path, monkeypatch):
    db, mcp, api, ot_id = seed_mapped_card(tmp_path, monkeypatch)
    set_task_fields(
        db,
        "t_abc",
        title="Hermes new title",
        body="Hermes new body",
        priority=2,
        assignee="agent_b",
    )
    summary = run_sync(tmp_path, mcp, db)
    assert summary["updated"] == 1
    assert summary["ot_updated"] == 0
    assert api.calls == []
    updates = mcp.tool_calls("update_tasks")
    assert len(updates) == 1
    item = updates[0]["items"][0]
    assert item["id"] == ot_id
    assert item["title"] == "Hermes new title"
    assert item["description"] == "Hermes new body\n\nHermes card t_abc"
    assert item["priority"] == sync.hermes_priority_to_ot(2)
    assert item["assignee"] == "AgentB"
    assert mcp.tasks[ot_id]["title"] == "Hermes new title"


def test_ot_merge_idle_tick_no_hermes_writes_or_state_change(tmp_path, monkeypatch):
    db, mcp, api, ot_id = seed_mapped_card(tmp_path, monkeypatch)
    state_file = tmp_path / "state.json"
    log_file = tmp_path / "sync.log"
    mtime = state_file.stat().st_mtime_ns
    log_before = log_file.read_text("utf-8")
    summary = run_sync(tmp_path, mcp, db)
    assert api.calls == []
    assert summary["ot_updated"] == 0
    assert summary["conflicts"] == 0
    assert summary["section_noop"] == 0
    assert state_file.stat().st_mtime_ns == mtime
    assert log_file.read_text("utf-8") == log_before


@pytest.mark.parametrize(
    "field,ot_val,hermes_val,item_key,item_val",
    [
        ("title", "OT title", "Hermes title", "title", "Hermes title"),
        ("priority", 1, 2, "priority", sync.hermes_priority_to_ot(2)),
    ],
)
def test_ot_merge_conflict_hermes_wins_and_logs_once(
    tmp_path, monkeypatch, field, ot_val, hermes_val, item_key, item_val
):
    db, mcp, api, ot_id = seed_mapped_card(tmp_path, monkeypatch)
    mcp.tasks[ot_id][field] = ot_val
    set_task_fields(db, "t_abc", **{field: hermes_val})
    summary = run_sync(tmp_path, mcp, db)
    assert summary["conflicts"] == 1
    assert api.tool_calls("edit_task") == []
    line = f"conflict: default:t_abc {field} changed on both sides; Hermes wins"
    log = (tmp_path / "sync.log").read_text("utf-8")
    assert log.count(line) == 1
    updates = mcp.tool_calls("update_tasks")
    assert len(updates) == 1
    item = updates[0]["items"][0]
    assert item["id"] == ot_id
    assert item[item_key] == item_val
    assert mcp.tasks[ot_id][field] == item_val
    # second tick: no repeat conflict log/count, no edit
    summary2 = run_sync(tmp_path, mcp, db)
    assert summary2["conflicts"] == 0
    assert (tmp_path / "sync.log").read_text("utf-8").count(line) == 1
    assert api.tool_calls("edit_task") == []


@pytest.mark.parametrize("mode", ["false", "raise"])
def test_ot_assignee_deferred_then_retried(tmp_path, monkeypatch, mode):
    db, mcp, api, ot_id = seed_mapped_card(tmp_path, monkeypatch)
    mcp.tasks[ot_id]["title"] = "New title"
    mcp.tasks[ot_id]["assignee"] = "AgentB"
    if mode == "false":
        api.refuse_reassign = True
    else:
        api.reassign_error = "card is running"
    summary = run_sync(tmp_path, mcp, db)
    # Current implementation defers the whole card edit with the assignee.
    assert summary["ot_updated"] == 0
    assert api.tool_calls("edit_task") == []
    assert len(api.tool_calls("reassign_task")) == 1
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert entry["snap"]["title"] == "Card title"
    assert entry["snap"]["assignee"] == "AgentA"
    pending = entry["ot_pending"]
    assert pending["kind"] == "assignee"
    assert pending["attempts"] == 1
    assert "next_retry_at" in pending
    assert pending["last_error"]
    assert task_status(db, "t_abc") == "ready"
    # retry: allow reassignment, backoff 0 -> due next tick
    api.refuse_reassign = False
    api.reassign_error = None
    summary2 = run_sync(tmp_path, mcp, db)
    assert summary2["ot_updated"] == 1
    edits = api.tool_calls("edit_task")
    assert len(edits) == 1
    assert edits[0]["title"] == "New title"
    assert "body" not in edits[0]
    reassigns = api.tool_calls("reassign_task")
    assert len(reassigns) == 2
    assert reassigns[-1] == {"task_id": "t_abc", "profile": "agent_b"}
    entry2 = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert "ot_pending" not in entry2
    assert entry2["snap"]["title"] == "New title"
    assert entry2["snap"]["assignee"] == "AgentB"
    assert entry2["hsnap"]["title"] == "New title"
    assert entry2["hsnap"]["assignee"] == "agent_b"
    assert entry2["assignee"] == "AgentB"
    assert task_status(db, "t_abc") == "ready"


def test_ot_merge_unmapped_assignee_logs_once_no_reassign(tmp_path, monkeypatch):
    db, mcp, api, ot_id = seed_mapped_card(tmp_path, monkeypatch)
    mcp.tasks[ot_id]["assignee"] = "Guest"
    summary = run_sync(tmp_path, mcp, db)
    assert summary["ot_updated"] == 0
    assert api.tool_calls("reassign_task") == []
    line = (
        "ot->hermes: default:t_abc assignee Guest has no Hermes profile; not reassigned"
    )
    log = (tmp_path / "sync.log").read_text("utf-8")
    assert log.count(line) == 1
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert entry["ot_unmapped_assignee"] == "Guest"
    assert entry["snap"]["assignee"] == "AgentA"
    summary2 = run_sync(tmp_path, mcp, db)
    assert summary2["ot_updated"] == 0
    assert api.tool_calls("reassign_task") == []
    assert (tmp_path / "sync.log").read_text("utf-8").count(line) == 1
    # once the mapping exists, the next engine reassigns the card
    mapped = {
        "default": "MyAgent",
        "agent_a": "AgentA",
        "agent_b": "AgentB",
        "agent_c": "AgentC",
        "agent_d": "AgentD",
        "guest": "Guest",
    }
    summary3 = run_sync(tmp_path, mcp, db, cfg_overrides={"assignee_map": mapped})
    assert summary3["ot_updated"] == 1
    assert api.tool_calls("reassign_task") == [{"task_id": "t_abc", "profile": "guest"}]
    entry3 = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert "ot_unmapped_assignee" not in entry3
    assert entry3["snap"]["assignee"] == "Guest"
    assert entry3["hsnap"]["assignee"] == "guest"
    assert entry3["assignee"] == "Guest"
    conn = sqlite3.connect(db)
    assignee = conn.execute("SELECT assignee FROM tasks WHERE id = 't_abc'").fetchone()[
        0
    ]
    conn.close()
    assert assignee == "guest"
    assert (tmp_path / "sync.log").read_text("utf-8").count(line) == 1


# ---- C) comments both ways


def test_ot_comment_mirrors_to_hermes_once(tmp_path, monkeypatch):
    db = make_db(tmp_path)
    mcp = FakeMcp()
    seed_ot_task(mcp, "ot-100", "OT task", description="Desc", assignee="MyAgent")
    api = install_kanban_api(monkeypatch, db)
    run_sync(tmp_path, mcp, db)
    assert load_state(tmp_path)["tasks"]["default:hcard-1"]["ot_comment_watermark"] == 0
    mcp.seed_comment("ot-100", "Please check", author="Nour", cid=101)
    summary = run_sync(tmp_path, mcp, db)
    assert summary["ot_commented"] == 1
    assert api.tool_calls("add_comment") == [
        {
            "task_id": "hcard-1",
            "author": "opentodo",
            "body": "[OpenTodo] Nour: Please check",
        }
    ]
    entry = load_state(tmp_path)["tasks"]["default:hcard-1"]
    assert "101" in entry["ot_seen_comments"]
    assert entry["ot_comment_watermark"] == 101
    summary2 = run_sync(tmp_path, mcp, db)
    assert summary2["ot_commented"] == 0
    assert len(api.tool_calls("add_comment")) == 1


def test_forward_comments_skip_opentodo_echo_and_advance_watermark(tmp_path):
    db = make_db(tmp_path)
    add_task(db, "t_abc", "Card")
    mcp = FakeMcp()
    run_sync(tmp_path, mcp, db)
    add_comment(db, "t_abc", "opentodo", "x")
    add_comment(db, "t_abc", "agent_a", "[OpenTodo] hello")
    summary = run_sync(tmp_path, mcp, db)
    assert mcp.tool_calls("add_comment") == []
    assert summary["commented"] == 0
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert entry["last_comment_id"] == 2
    assert entry["pending"] is False
    add_comment(db, "t_abc", "agent_a", "real note")
    summary = run_sync(tmp_path, mcp, db)
    calls = mcp.tool_calls("add_comment")
    assert len(calls) == 1
    assert calls[0]["body"] == "**agent_a**: real note"
    assert load_state(tmp_path)["tasks"]["default:t_abc"]["last_comment_id"] == 3


def test_forward_comment_records_mirrored_id_and_ot_does_not_echo(
    tmp_path, monkeypatch
):
    db, mcp, api, ot_id = seed_mapped_card(tmp_path, monkeypatch)
    # Hermes-side comment is mirrored to OpenTodo and its deterministic id recorded
    add_comment(db, "t_abc", "agent_a", "hello")
    summary = run_sync(tmp_path, mcp, db)
    assert summary["commented"] == 1
    cid = sync.deterministic_uuid("default", "t_abc", "comment:1")
    calls = mcp.tool_calls("add_comment")
    assert calls[-1] == {
        "task_id": ot_id,
        "body": "**agent_a**: hello",
        "id": cid,
    }
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert cid in entry["mirrored_ot_comment_ids"]
    assert len(entry["mirrored_ot_comment_ids"]) <= 80
    # next tick get_task returns that OT comment; it must not be mirrored back
    summary = run_sync(tmp_path, mcp, db)
    assert summary["ot_commented"] == 0
    assert api.tool_calls("add_comment") == []


def test_ot_comment_legacy_entry_mirrors_genuine_and_skips_mirror_shapes(
    tmp_path, monkeypatch
):
    db, mcp, api, ot_id = seed_mapped_card(tmp_path, monkeypatch)
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert "ot_comment_watermark" not in entry
    mcp.seed_comment(ot_id, "old five", author="Mohamed", cid=5)
    mcp.seed_comment(ot_id, "**agent_a**: already mirrored", author="Mohamed", cid=6)
    mcp.seed_comment(ot_id, "Working: agent_a", author="Mohamed", cid=7)
    mcp.seed_comment(ot_id, "old genuine", author="Nour", cid=8)
    summary = run_sync(tmp_path, mcp, db)
    assert summary["ot_commented"] == 2
    assert api.tool_calls("add_comment") == [
        {
            "task_id": "t_abc",
            "author": "opentodo",
            "body": "[OpenTodo] Mohamed: old five",
        },
        {
            "task_id": "t_abc",
            "author": "opentodo",
            "body": "[OpenTodo] Nour: old genuine",
        },
    ]
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert entry["ot_comment_watermark"] == 8
    for cid in ("5", "6", "7", "8"):
        assert cid in entry["ot_seen_comments"]
    # rerun is a no-op
    summary2 = run_sync(tmp_path, mcp, db)
    assert summary2["ot_commented"] == 0
    assert len(api.tool_calls("add_comment")) == 2
    # a newer genuine comment is still mirrored
    mcp.seed_comment(ot_id, "new note", author="Nour", cid=10)
    summary3 = run_sync(tmp_path, mcp, db)
    assert summary3["ot_commented"] == 1
    assert api.tool_calls("add_comment")[-1] == {
        "task_id": "t_abc",
        "author": "opentodo",
        "body": "[OpenTodo] Nour: new note",
    }
    assert load_state(tmp_path)["tasks"]["default:t_abc"]["ot_comment_watermark"] == 10


# ---- D) untick / reopen


def test_ot_untick_reopens_reverse_completed_card_once(tmp_path, monkeypatch):
    db, mcp, api, completer, ot_id = seed_reverse_completed(tmp_path, monkeypatch)
    reopen_calls = install_reopen_plugin(monkeypatch, db)
    mcp.tasks[ot_id]["completed"] = False
    summary = run_sync(tmp_path, mcp, db, complete_card=completer)
    assert summary["reverse_reopened"] == 1
    assert len(reopen_calls) == 1
    assert reopen_calls[0]["task_id"] == "t_abc"
    assert reopen_calls[0]["payload"].status == "todo"
    assert reopen_calls[0]["board"] == "default"
    assert task_status(db, "t_abc") == "todo"
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert "rev_done" not in entry
    assert "rev_done_reason" not in entry
    assert "rev_result" not in entry
    assert entry["completed"] is False
    assert entry["status"] == "todo"
    assert entry["last_status"] == "todo"
    assert entry["section"] == "Todo"
    assert entry["reopen_ot_id"] == ot_id
    assert "status:todo" in entry["seen"]
    assert "status:done" not in entry["seen"]
    log = (tmp_path / "sync.log").read_text("utf-8")
    assert (
        f"reverse: reopened Hermes card default:t_abc from OpenTodo task {ot_id}" in log
    )
    summary2 = run_sync(tmp_path, mcp, db, complete_card=completer)
    assert summary2["reverse_reopened"] == 0
    assert len(reopen_calls) == 1


def test_ot_untick_reopen_failure_comments_once_and_logs_once(tmp_path, monkeypatch):
    db, mcp, api, completer, ot_id = seed_reverse_completed(tmp_path, monkeypatch)
    monkeypatch.delitem(sys.modules, "hermes_dashboard_plugin_kanban", raising=False)
    monkeypatch.setattr(sync, "hermes_root", lambda: tmp_path / "missing-hermes")
    mcp.tasks[ot_id]["completed"] = False
    summary = run_sync(tmp_path, mcp, db, complete_card=completer)
    assert summary["reverse_reopened"] == 0
    assert task_status(db, "t_abc") == "done"
    assert api.tool_calls("add_comment") == [
        {
            "task_id": "t_abc",
            "author": "opentodo",
            "body": "Reopened in OpenTodo; reopen this card from the dashboard",
        }
    ]
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert entry["rev_done_reason"] == "reverse_completed"
    assert entry["completed"] is True
    assert entry["status"] == "done"
    pending = entry["ot_pending"]
    assert pending["kind"] == "reopen"
    assert pending["attempts"] == 1
    assert "next_retry_at" in pending
    assert "dashboard plugin API not found" in pending["last_error"]
    line = "reverse: cannot reopen default:t_abc from OpenTodo yet"
    log = (tmp_path / "sync.log").read_text("utf-8")
    assert log.count(line) == 1
    # second failing tick: no second comment, no second warning log
    state = load_state(tmp_path)
    state["tasks"]["default:t_abc"]["ot_pending"]["next_retry_at"] = 0
    (tmp_path / "state.json").write_text(json.dumps(state), "utf-8")
    summary2 = run_sync(tmp_path, mcp, db, complete_card=completer)
    assert summary2["reverse_reopened"] == 0
    assert len(api.tool_calls("add_comment")) == 1
    assert (tmp_path / "sync.log").read_text("utf-8").count(line) == 1
    assert task_status(db, "t_abc") == "done"
    entry2 = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert entry2["ot_pending"]["attempts"] == 2


def test_ot_untick_ignored_when_hermes_completed_card(tmp_path, monkeypatch):
    db = make_db(tmp_path)
    add_task(db, "t_abc", "Card", status="running")
    mcp = FakeMcp()
    install_kanban_api(monkeypatch, db)
    completer = FakeCompleter(db)
    overrides = {"complete_on_done": True}
    run_sync(tmp_path, mcp, db, cfg_overrides=overrides, complete_card=completer)
    ot_id = load_state(tmp_path)["tasks"]["default:t_abc"]["ot_id"]
    set_status(db, "t_abc", "done", result="worker finished")
    run_sync(tmp_path, mcp, db, cfg_overrides=overrides, complete_card=completer)
    assert mcp.tasks[ot_id]["completed"] is True
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert entry["rev_done_reason"] == "hermes_done"
    reopen_calls = install_reopen_plugin(monkeypatch, db)
    mcp.tasks[ot_id]["completed"] = False
    summary = run_sync(
        tmp_path, mcp, db, cfg_overrides=overrides, complete_card=completer
    )
    assert summary["ot_untick_ignored"] == 1
    assert summary["reverse_reopened"] == 0
    assert reopen_calls == []
    assert task_status(db, "t_abc") == "done"
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert entry["ot_untick_ignored"]
    assert entry["rev_done_reason"] == "hermes_done"
    line = (
        f"reverse: OpenTodo task {ot_id} unticked for Hermes-origin completion "
        "default:t_abc; ignoring (Hermes completed it)"
    )
    log = (tmp_path / "sync.log").read_text("utf-8")
    assert log.count(line) == 1
    summary2 = run_sync(
        tmp_path, mcp, db, cfg_overrides=overrides, complete_card=completer
    )
    assert summary2["ot_untick_ignored"] == 0
    assert reopen_calls == []
    assert (tmp_path / "sync.log").read_text("utf-8").count(line) == 1


def test_ot_untick_reopen_deferred_while_card_running(tmp_path, monkeypatch):
    db, mcp, api, completer, ot_id = seed_reverse_completed(tmp_path, monkeypatch)
    reopen_calls = install_reopen_plugin(monkeypatch, db)
    set_status(db, "t_abc", "running")
    mcp.tasks[ot_id]["section_id"] = RUNNING_ID
    mcp.tasks[ot_id]["completed"] = False
    # keep the forward pass off the card so reverse_pass sees the rev_done entry
    state = load_state(tmp_path)
    state["tasks"]["default:t_abc"]["next_retry_at"] = time.time() + 60
    (tmp_path / "state.json").write_text(json.dumps(state), "utf-8")
    summary = run_sync(tmp_path, mcp, db, complete_card=completer)
    assert summary["reverse_reopened"] == 0
    assert reopen_calls == []
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert entry["rev_done_reason"] == "reverse_completed"
    pending = entry["ot_pending"]
    assert pending["kind"] == "reopen"
    assert pending["attempts"] == 1
    assert "next_retry_at" in pending
    assert "running" in pending["last_error"]
    log = (tmp_path / "sync.log").read_text("utf-8")
    assert "reverse: cannot reopen default:t_abc while running; deferred" in log
    assert task_status(db, "t_abc") == "running"
    # release the worker claim: next tick reopens
    set_status(db, "t_abc", "done")
    state = load_state(tmp_path)
    state["tasks"]["default:t_abc"].pop("next_retry_at", None)
    state["tasks"]["default:t_abc"]["ot_pending"]["next_retry_at"] = 0
    (tmp_path / "state.json").write_text(json.dumps(state), "utf-8")
    summary2 = run_sync(tmp_path, mcp, db, complete_card=completer)
    assert summary2["reverse_reopened"] == 1
    assert len(reopen_calls) == 1
    assert task_status(db, "t_abc") == "todo"
    entry2 = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert "ot_pending" not in entry2
    assert "rev_done" not in entry2
    assert entry2["completed"] is False
    assert entry2["status"] == "todo"
    assert entry2["last_status"] == "todo"
    assert entry2["section"] == "Todo"
    assert entry2["reopen_ot_id"] == ot_id


def test_deleted_ot_task_with_reverse_completed_not_reopened(tmp_path, monkeypatch):
    db, mcp, api, completer, ot_id = seed_reverse_completed(tmp_path, monkeypatch)
    reopen_calls = install_reopen_plugin(monkeypatch, db)
    mcp.delete_task(ot_id)
    summary = run_sync(tmp_path, mcp, db, complete_card=completer)
    assert summary["reverse_reopened"] == 0
    assert reopen_calls == []
    assert task_status(db, "t_abc") == "done"
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert entry["rev_done_reason"] == "reverse_completed"
    assert "reverse: reopened" not in (tmp_path / "sync.log").read_text("utf-8")


# ---- E) section no-op


def test_ot_section_move_is_noop_and_forward_moves_back(tmp_path, monkeypatch):
    db, mcp, api, ot_id = seed_mapped_card(tmp_path, monkeypatch)
    mcp.tasks[ot_id]["section_id"] = REVIEW_ID
    summary = run_sync(tmp_path, mcp, db)
    assert summary["section_noop"] == 1
    assert summary["moved"] == 1
    assert task_status(db, "t_abc") == "ready"
    assert api.tool_calls("edit_task") == []
    assert api.tool_calls("reassign_task") == []
    assert mcp.tasks[ot_id]["section_id"] == READY_ID
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert entry["section"] == "Ready"
    line = (
        "section_noop: default:t_abc moved to Review in OpenTodo;"
        " Hermes status ready keeps Ready"
    )
    log = (tmp_path / "sync.log").read_text("utf-8")
    assert log.count(line) == 1
    summary2 = run_sync(tmp_path, mcp, db)
    assert summary2["section_noop"] == 0
    assert (tmp_path / "sync.log").read_text("utf-8").count(line) == 1


@pytest.mark.parametrize(
    ("status", "ot_section"),
    [
        ("ready", "Triage"),
        ("ready", "Todo"),
        ("ready", "Scheduled"),
        ("ready", "Running"),
        ("ready", "Blocked"),
        ("ready", "Review"),
        ("todo", "Ready"),
    ],
)
def test_ot_section_noop_covers_all_open_sections(
    tmp_path, monkeypatch, status, ot_section
):
    db, mcp, api, ot_id = seed_mapped_card(tmp_path, monkeypatch, status=status)
    mcp.tasks[ot_id]["section_id"] = DEFAULT_SECTION_IDS[ot_section]
    summary = run_sync(tmp_path, mcp, db)
    assert summary["section_noop"] == 1
    log = (tmp_path / "sync.log").read_text("utf-8")
    assert f"section_noop: default:t_abc moved to {ot_section} in OpenTodo;" in log


# ---- transient MCP errors during the OT -> Hermes pass


def test_get_task_transient_error_records_error_and_other_tasks_continue(
    tmp_path, monkeypatch
):
    db = make_db(tmp_path)
    add_task(db, "t_a", "Card A", status="ready", assignee="agent_a", created_at=100)
    add_task(db, "t_b", "Card B", status="ready", assignee="agent_a", created_at=200)
    mcp = FakeMcp()
    install_kanban_api(monkeypatch, db)
    run_sync(tmp_path, mcp, db)
    state = load_state(tmp_path)
    ot_a = state["tasks"]["default:t_a"]["ot_id"]
    ot_b = state["tasks"]["default:t_b"]["ot_id"]
    set_task_fields(db, "t_b", title="B changed")
    mcp.fail_tools["get_task"] = sync.McpError("HTTP 503", code=503)
    summary = run_sync(tmp_path, mcp, db)
    assert any("ot get_task" in str(err) for err in summary["errors"])
    assert summary["updated"] == 1
    assert mcp.tasks[ot_b]["title"] == "B changed"
    assert mcp.tasks[ot_a]["title"] == "Card A"
    state2 = load_state(tmp_path)
    assert "default:t_a" in state2["tasks"]
    assert "default:t_b" in state2["tasks"]


def test_list_tasks_transient_error_records_error_and_tick_continues(
    tmp_path, monkeypatch
):
    db, mcp, api, ot_id = seed_mapped_card(tmp_path, monkeypatch)
    set_task_fields(db, "t_abc", title="Changed")
    mcp.fail_tools["list_tasks"] = sync.McpError("HTTP 503", code=503)
    summary = run_sync(tmp_path, mcp, db)
    assert any("ot list_tasks" in str(err) for err in summary["errors"])
    assert summary["updated"] == 1
    assert mcp.tasks[ot_id]["title"] == "Changed"


# ---- review-fix regressions (v0.4.0 part 2)


@pytest.mark.parametrize("status", ["done", "archived"])
def test_ot_backfill_hermes_closed_card_not_wedged(tmp_path, monkeypatch, status):
    db = make_db(tmp_path)
    add_task(
        db,
        "t_done",
        "Done in OT",
        status=status,
        assignee="default",
        body="Completed work",
        result="finished",
    )
    mcp = FakeMcp()
    seed_ot_task(
        mcp,
        "ot-done",
        "Done in OT",
        description="Completed work",
        section_id=DONE_ID,
        assignee="MyAgent",
        priority=4,
        completed=True,
        completed_at="2026-12-21T13:54:29Z",
    )
    api = install_kanban_api(monkeypatch, db)
    state = sync._empty_state()
    state["tasks"]["default:t_done"] = {
        "origin": "opentodo",
        "ot_id": "ot-done",
        "status": "ready",
        "last_status": "ready",
        "section": "Ready",
        "assignee": "MyAgent",
        "title": "Done in OT",
        "snap": {
            "title": "Done in OT",
            "description": "Completed work",
            "priority": 4,
            "assignee": "MyAgent",
        },
        "hsnap": {
            "title": "Done in OT",
            "body": "Completed work",
            "priority": 0,
            "assignee": "default",
        },
        "seen": ["status:ready"],
        "last_comment_id": 0,
        "ot_comment_watermark": 0,
        "ot_seen_comments": [],
        "mirrored_ot_comment_ids": [],
        "synced_at": 100,
    }
    state["meta"]["bootstrap"] = {"done": True, "at": 1, "cards": 1}
    state["meta"]["migrations"] = {"v040_sections": True}
    state["ot_tasks"] = {
        "ot-done": {
            "pending": True,
            "attempts": 1,
            "next_retry_at": 0,
            "last_error": "x",
            "updated_at": int(time.time()),
        }
    }
    (tmp_path / "state.json").write_text(json.dumps(state), "utf-8")
    completer = FakeCompleter(db)
    summary = run_sync(tmp_path, mcp, db, complete_card=completer)
    assert completer.calls == []
    assert api.tool_calls("create_task") == []
    assert api.tool_calls("complete_task") == []
    state2 = load_state(tmp_path)
    entry = state2["tasks"]["default:t_done"]
    assert entry["completed"] is True
    assert entry["rev_done"]
    assert entry["rev_done_reason"] == f"hermes_{status}"
    assert entry["rev_result"] == "finished"
    assert entry["status"] == status
    assert entry["last_status"] == status
    assert entry["section"] == "Done"
    assert entry["seen"] == [f"status:{status}"]
    assert "ot-done" not in state2["ot_tasks"]
    assert state2["meta"]["migrations"]["v040_ot_backfill"] is True
    assert summary["ot_updated"] == 0
    # rerun no changes
    summary2 = run_sync(tmp_path, mcp, db, complete_card=completer)
    assert completer.calls == []
    assert summary2["ot_created"] == 0
    assert load_state(tmp_path)["tasks"]["default:t_done"] == entry


def test_ot_backfill_truncated_list_does_not_set_migration_flag(tmp_path, monkeypatch):
    db = make_db(tmp_path)
    mcp = FakeMcp()
    seed_ot_task(
        mcp,
        "ot-done",
        "Done in OT",
        description="Completed work",
        section_id=DONE_ID,
        assignee="MyAgent",
        priority=4,
        completed=True,
        completed_at="2026-12-21T13:54:29Z",
    )
    api = install_kanban_api(monkeypatch, db)
    completer = FakeCompleter(db)
    orig_call_tool = mcp.call_tool
    page_task = {
        "id": "ot-done",
        "section_id": DONE_ID,
        "untrusted_text": {
            "title": "Done in OT",
            "description": "Completed work",
        },
        "completed": True,
        "completed_at": "2026-12-21T13:54:29Z",
        "priority": 4,
        "assignee": "MyAgent",
    }

    def paginated(name, arguments):
        if name == "list_tasks" and arguments.get("include_completed"):
            return {"tasks": [dict(page_task)], "next_cursor": "more"}
        return orig_call_tool(name, arguments)

    mcp.call_tool = paginated
    summary = run_sync(tmp_path, mcp, db, complete_card=completer)
    assert summary["ot_created"] == 1
    assert len(api.tool_calls("create_task")) == 1
    state = load_state(tmp_path)
    assert not (state["meta"].get("migrations") or {}).get("v040_ot_backfill")
    assert len(state["tasks"]) == 1
    assert state["tasks"]["default:hcard-1"]["completed"] is True
    # restore normal list_tasks: next tick sets the flag without duplicating the card
    mcp.call_tool = orig_call_tool
    summary2 = run_sync(tmp_path, mcp, db, complete_card=completer)
    assert len(api.tool_calls("create_task")) == 1
    assert summary2["ot_created"] == 0
    state2 = load_state(tmp_path)
    assert state2["meta"]["migrations"]["v040_ot_backfill"] is True
    assert len(state2["tasks"]) == 1


def test_ot_list_tasks_missing_section_id_is_safe_and_idle(tmp_path, monkeypatch):
    db, mcp, api, ot_id = seed_mapped_card(tmp_path, monkeypatch)
    orig_call_tool = mcp.call_tool

    def strip_section(name, arguments):
        res = orig_call_tool(name, arguments)
        if name == "list_tasks":
            for task in res.get("tasks") or []:
                task.pop("section_id", None)
        return res

    mcp.call_tool = strip_section
    state_file = tmp_path / "state.json"
    log_file = tmp_path / "sync.log"
    before = load_state(tmp_path)
    mtime = state_file.stat().st_mtime_ns
    log_before = log_file.read_text("utf-8")
    summary = run_sync(tmp_path, mcp, db)
    assert summary["section_noop"] == 0
    assert mcp.tool_calls("move_tasks") == []
    assert "section_noop" not in (tmp_path / "sync.log").read_text("utf-8")
    after = load_state(tmp_path)
    assert after == before
    assert after["tasks"]["default:t_abc"]["section"] == "Ready"
    assert state_file.stat().st_mtime_ns == mtime
    assert log_file.read_text("utf-8") == log_before
    summary2 = run_sync(tmp_path, mcp, db)
    assert summary2["section_noop"] == 0
    assert mcp.tool_calls("move_tasks") == []
    assert load_state(tmp_path) == before
    assert state_file.stat().st_mtime_ns == mtime


def test_ot_rotation_when_candidates_exceed_get_task_budget(tmp_path, monkeypatch):
    db = make_db(tmp_path)
    add_task(db, "t_a", "Card A", status="ready", assignee="agent_a", created_at=100)
    add_task(db, "t_b", "Card B", status="ready", assignee="agent_a", created_at=200)
    add_task(db, "t_c", "Card C", status="ready", assignee="agent_a", created_at=300)
    mcp = FakeMcp()
    api = install_kanban_api(monkeypatch, db)
    run_sync(tmp_path, mcp, db)
    state = load_state(tmp_path)
    ot_ids = {
        tid: state["tasks"][f"default:{tid}"]["ot_id"] for tid in ("t_a", "t_b", "t_c")
    }
    assert ot_ids == {"t_a": "ot-1", "t_b": "ot-2", "t_c": "ot-3"}
    for idx, tid in enumerate(("t_a", "t_b", "t_c"), start=1):
        mcp.tasks[ot_ids[tid]]["title"] = f"New {idx}"
    overrides = {"max_tasks_per_tick": 2}
    summary = run_sync(tmp_path, mcp, db, cfg_overrides=overrides)
    assert summary["ot_updated"] == 2
    assert load_state(tmp_path)["meta"]["ot_get_cursor"] == "ot-2"
    edits = api.tool_calls("edit_task")
    assert [(e["task_id"], e["title"]) for e in edits] == [
        ("t_a", "New 1"),
        ("t_b", "New 2"),
    ]
    conn = sqlite3.connect(db)
    rows = dict(conn.execute("SELECT id, title FROM tasks").fetchall())
    conn.close()
    assert rows == {"t_a": "New 1", "t_b": "New 2", "t_c": "Card C"}
    # second tick rotates: the remaining task is processed, then the next rotation starts
    summary2 = run_sync(tmp_path, mcp, db, cfg_overrides=overrides)
    assert summary2["ot_updated"] == 1
    edits2 = api.tool_calls("edit_task")
    assert [(e["task_id"], e["title"]) for e in edits2] == [
        ("t_a", "New 1"),
        ("t_b", "New 2"),
        ("t_c", "New 3"),
    ]
    conn = sqlite3.connect(db)
    rows = dict(conn.execute("SELECT id, title FROM tasks").fetchall())
    conn.close()
    assert rows == {"t_a": "New 1", "t_b": "New 2", "t_c": "New 3"}
    assert load_state(tmp_path)["meta"]["ot_get_cursor"] == "ot-1"


def _remap_card_ot_ids(tmp_path, db, remap):
    state = load_state(tmp_path)
    for tid, (oid, title) in remap.items():
        entry = state["tasks"][f"default:{tid}"]
        entry["ot_id"] = oid
        entry["title"] = title
        entry["snap"]["title"] = title
        entry["hsnap"]["title"] = title
        set_task_fields(db, tid, title=title)
    (tmp_path / "state.json").write_text(json.dumps(state), "utf-8")


def test_ot_rotation_sorts_by_ot_id_when_card_order_is_reversed(tmp_path, monkeypatch):
    db = make_db(tmp_path)
    add_task(db, "t_a", "Card A", status="ready", assignee="agent_a", created_at=100)
    add_task(db, "t_b", "Card B", status="ready", assignee="agent_a", created_at=200)
    add_task(db, "t_c", "Card C", status="ready", assignee="agent_a", created_at=300)
    mcp = FakeMcp()
    api = install_kanban_api(monkeypatch, db)
    run_sync(tmp_path, mcp, db)
    # card-key order t_a(ot-3), t_b(ot-2), t_c(ot-1) is the reverse of ot_id order
    _remap_card_ot_ids(
        tmp_path,
        db,
        {
            "t_a": ("ot-3", "Card C"),
            "t_b": ("ot-2", "Card B"),
            "t_c": ("ot-1", "Card A"),
        },
    )
    for idx, oid in enumerate(("ot-1", "ot-2", "ot-3"), start=1):
        mcp.tasks[oid]["title"] = f"New {idx}"
    overrides = {"max_tasks_per_tick": 2}
    summary = run_sync(tmp_path, mcp, db, cfg_overrides=overrides)
    assert summary["ot_updated"] == 2
    assert load_state(tmp_path)["meta"]["ot_get_cursor"] == "ot-2"
    edits = api.tool_calls("edit_task")
    assert [(e["task_id"], e["title"]) for e in edits] == [
        ("t_c", "New 1"),
        ("t_b", "New 2"),
    ]
    conn = sqlite3.connect(db)
    rows = dict(conn.execute("SELECT id, title FROM tasks").fetchall())
    conn.close()
    assert rows == {"t_a": "Card C", "t_b": "New 2", "t_c": "New 1"}
    # tick 2 rotates past the cursor to ot-3 (t_a): no task starved
    summary2 = run_sync(tmp_path, mcp, db, cfg_overrides=overrides)
    assert summary2["ot_updated"] == 1
    edits2 = api.tool_calls("edit_task")
    assert [(e["task_id"], e["title"]) for e in edits2] == [
        ("t_c", "New 1"),
        ("t_b", "New 2"),
        ("t_a", "New 3"),
    ]
    conn = sqlite3.connect(db)
    rows = dict(conn.execute("SELECT id, title FROM tasks").fetchall())
    conn.close()
    assert rows == {"t_a": "New 3", "t_b": "New 2", "t_c": "New 1"}
    assert load_state(tmp_path)["meta"]["ot_get_cursor"] == "ot-1"


def test_ot_rotation_mixed_ot_ids_first_key_above_cursor(tmp_path, monkeypatch):
    db = make_db(tmp_path)
    add_task(db, "t_a", "Card A", status="ready", assignee="agent_a", created_at=100)
    add_task(db, "t_b", "Card B", status="ready", assignee="agent_a", created_at=200)
    add_task(db, "t_c", "Card C", status="ready", assignee="agent_a", created_at=300)
    mcp = FakeMcp()
    api = install_kanban_api(monkeypatch, db)
    run_sync(tmp_path, mcp, db)
    # first card key maps to ot-3 (> max_get-th ot-2), the old stalling shape
    _remap_card_ot_ids(
        tmp_path,
        db,
        {
            "t_a": ("ot-3", "Card C"),
            "t_b": ("ot-1", "Card A"),
            "t_c": ("ot-2", "Card B"),
        },
    )
    for idx, oid in enumerate(("ot-1", "ot-2", "ot-3"), start=1):
        mcp.tasks[oid]["title"] = f"New {idx}"
    overrides = {"max_tasks_per_tick": 2}
    summary = run_sync(tmp_path, mcp, db, cfg_overrides=overrides)
    assert summary["ot_updated"] == 2
    assert load_state(tmp_path)["meta"]["ot_get_cursor"] == "ot-2"
    edits = api.tool_calls("edit_task")
    assert [(e["task_id"], e["title"]) for e in edits] == [
        ("t_b", "New 1"),
        ("t_c", "New 2"),
    ]
    summary2 = run_sync(tmp_path, mcp, db, cfg_overrides=overrides)
    assert summary2["ot_updated"] == 1
    edits2 = api.tool_calls("edit_task")
    assert [(e["task_id"], e["title"]) for e in edits2] == [
        ("t_b", "New 1"),
        ("t_c", "New 2"),
        ("t_a", "New 3"),
    ]
    conn = sqlite3.connect(db)
    rows = dict(conn.execute("SELECT id, title FROM tasks").fetchall())
    conn.close()
    assert rows == {"t_a": "New 3", "t_b": "New 1", "t_c": "New 2"}
    assert load_state(tmp_path)["meta"]["ot_get_cursor"] == "ot-1"


def test_ot_body_sent_to_hermes_is_excerpted_and_redacted(tmp_path, monkeypatch):
    secret = "api_key=supersecretvalue123 token: abcdefghijklmnop1234567890"
    long_desc = f"Intro {secret} " + "detail " * 200
    db = make_db(tmp_path)
    mcp = FakeMcp()
    seed_ot_task(mcp, "ot-100", "OT task", description=long_desc, assignee="MyAgent")
    api = install_kanban_api(monkeypatch, db)
    summary = run_sync(tmp_path, mcp, db)
    assert summary["ot_created"] == 1
    body = api.tool_calls("create_task")[0]["body"]
    assert len(body) <= 800
    assert body.startswith("Intro ")
    assert "supersecretvalue123" not in body
    assert "abcdefghijklmnop1234567890" not in body
    entry = load_state(tmp_path)["tasks"]["default:hcard-1"]
    assert entry["hsnap"]["body"] == body
    conn = sqlite3.connect(db)
    stored = conn.execute("SELECT body FROM tasks WHERE id = 'hcard-1'").fetchone()[0]
    conn.close()
    assert stored == body
    # OT-only description edit path
    edit_desc = f"Edited {secret} " + "detail " * 200
    mcp.tasks["ot-100"]["description"] = edit_desc
    summary2 = run_sync(tmp_path, mcp, db)
    assert summary2["ot_updated"] == 1
    edits = api.tool_calls("edit_task")
    assert len(edits) == 1
    assert set(edits[0]) == {"task_id", "body"}
    edited_body = edits[0]["body"]
    assert len(edited_body) <= 800
    assert edited_body.startswith("Edited ")
    assert "supersecretvalue123" not in edited_body
    assert "abcdefghijklmnop1234567890" not in edited_body
    conn = sqlite3.connect(db)
    stored = conn.execute("SELECT body FROM tasks WHERE id = 'hcard-1'").fetchone()[0]
    conn.close()
    assert stored == edited_body
    entry2 = load_state(tmp_path)["tasks"]["default:hcard-1"]
    assert entry2["hsnap"]["body"] == edited_body


def test_ot_untick_reopen_loads_dashboard_plugin_from_file(tmp_path, monkeypatch):
    db, mcp, api, completer, ot_id = seed_reverse_completed(tmp_path, monkeypatch)
    fake_root = tmp_path / "fake-hermes"
    plugin_dir = fake_root / "hermes-agent" / "plugins" / "kanban" / "dashboard"
    plugin_dir.mkdir(parents=True)
    plugin_file = plugin_dir / "plugin_api.py"
    plugin_file.write_text(
        "import sqlite3\n"
        f"DB = {str(db)!r}\n"
        "CALLS = []\n"
        "class UpdateTaskBody:\n"
        "    def __init__(self, **kwargs):\n"
        "        self.kwargs = kwargs\n"
        "        for key, value in kwargs.items():\n"
        "            setattr(self, key, value)\n"
        "def update_task(task_id, payload, board=None):\n"
        "    CALLS.append({'task_id': task_id, 'status': payload.status,"
        " 'board': board})\n"
        "    conn = sqlite3.connect(DB)\n"
        "    conn.execute(\"UPDATE tasks SET status = 'todo' WHERE id = ?\","
        " (task_id,))\n"
        "    conn.commit()\n"
        "    conn.close()\n"
        "    return {'task': {'id': task_id, 'status': 'todo'}}\n",
        "utf-8",
    )
    monkeypatch.setattr(sync, "hermes_root", lambda: fake_root)
    monkeypatch.setattr(sys, "path", list(sys.path))
    sys.modules.pop("hermes_dashboard_plugin_kanban", None)
    try:
        assert "hermes_dashboard_plugin_kanban" not in sys.modules
        mcp.tasks[ot_id]["completed"] = False
        summary = run_sync(tmp_path, mcp, db, complete_card=completer)
        assert summary["reverse_reopened"] == 1
        assert task_status(db, "t_abc") == "todo"
        mod = sys.modules.get("hermes_dashboard_plugin_kanban")
        assert mod is not None
        assert Path(mod.__file__) == plugin_file
        assert mod.CALLS == [{"task_id": "t_abc", "status": "todo", "board": "default"}]
        entry = load_state(tmp_path)["tasks"]["default:t_abc"]
        assert entry["status"] == "todo"
        assert entry["last_status"] == "todo"
        assert entry["section"] == "Todo"
        assert entry["reopen_ot_id"] == ot_id
        assert "rev_done" not in entry
        log = (tmp_path / "sync.log").read_text("utf-8")
        assert "reverse: reopened Hermes card default:t_abc" in log
    finally:
        sys.modules.pop("hermes_dashboard_plugin_kanban", None)


def test_prune_stale_ot_tasks_bucket_entries(tmp_path, monkeypatch):
    db, mcp, api, ot_id = seed_mapped_card(tmp_path, monkeypatch)
    state = load_state(tmp_path)
    now = int(time.time())
    state["ot_tasks"] = {
        "stale-ot": {
            "pending": True,
            "attempts": 3,
            "next_retry_at": 0,
            "last_error": "x",
            "updated_at": now - 1000,
        },
        "fresh-ot": {
            "pending": True,
            "attempts": 1,
            "next_retry_at": 0,
            "last_error": "y",
            "updated_at": now,
        },
    }
    (tmp_path / "state.json").write_text(json.dumps(state), "utf-8")
    overrides = {"gone_retention_seconds": 10}
    summary = run_sync(tmp_path, mcp, db, cfg_overrides=overrides)
    assert summary["pruned"] == 1
    state2 = load_state(tmp_path)
    assert set(state2["ot_tasks"]) == {"fresh-ot"}
    assert state2["ot_tasks"]["fresh-ot"]["updated_at"] == now
    summary2 = run_sync(tmp_path, mcp, db, cfg_overrides=overrides)
    assert "pruned" not in summary2
    assert set(load_state(tmp_path)["ot_tasks"]) == {"fresh-ot"}


def test_ot_create_retries_initial_status_for_real_api_shape(tmp_path, monkeypatch):
    db = make_db(tmp_path)
    mcp = FakeMcp()
    seed_ot_task(
        mcp,
        "ot-100",
        "Do the OT thing",
        description="Full OT description",
        assignee="MyAgent",
        priority=1,
    )
    api = install_kanban_api(monkeypatch, db)
    api.strict_initial_status = True
    summary = run_sync(tmp_path, mcp, db)
    assert summary["ot_created"] == 1
    assert summary["errors"] == []
    calls = api.tool_calls("create_task")
    assert len(calls) == 2
    assert calls[0]["initial_status"] == "ready"
    assert calls[1]["initial_status"] == "running"
    assert (
        calls[0]["idempotency_key"] == calls[1]["idempotency_key"] == "opentodo:ot-100"
    )
    assert task_status(db, "hcard-1") == "ready"
    entry = load_state(tmp_path)["tasks"]["default:hcard-1"]
    assert entry["origin"] == "opentodo"
    assert entry["ot_id"] == "ot-100"
    assert entry["status"] == "ready"
    assert entry["last_status"] == "ready"
    assert entry["section"] == "Ready"
    assert entry["seen"] == ["status:ready"]


def test_ot_task_assignee_reads_untrusted_text_live_list_rows(tmp_path, monkeypatch):
    assert (
        sync.SyncEngine._ot_task_assignee(
            {
                "id": "ot-1",
                "assignee_id": "assignee-uuid",
                "untrusted_text": {"assignee": " MyAgent "},
            }
        )
        == "MyAgent"
    )
    assert sync.SyncEngine._ot_task_assignee({"assignee": "AgentA"}) == "AgentA"
    assert (
        sync.SyncEngine._ot_task_assignee(
            {"assignee": "AgentA", "untrusted_text": {"assignee": "  "}}
        )
        == "AgentA"
    )
    assert (
        sync.SyncEngine._ot_task_assignee(
            {"assignee": "AgentA", "untrusted_text": "not-a-dict"}
        )
        == "AgentA"
    )
    assert sync.SyncEngine._ot_task_assignee({"untrusted_text": {}}) is None
    assert (
        sync.SyncEngine._ot_task_assignee({"untrusted_text": {"assignee": None}})
        is None
    )

    db, mcp, api, ot_id = seed_mapped_card(tmp_path, monkeypatch, live_shapes=True)
    summary = run_sync(tmp_path, mcp, db)
    assert summary["ot_updated"] == 0
    assert api.tool_calls("reassign_task") == []
    assert api.tool_calls("edit_task") == []
    assert "assignee deferred" not in (tmp_path / "sync.log").read_text("utf-8")
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert "ot_pending" not in entry
    assert entry["snap"]["assignee"] == "AgentA"
    assert entry["hsnap"]["assignee"] == "agent_a"


def test_ot_create_from_live_list_row_with_untrusted_text_assignee(
    tmp_path, monkeypatch
):
    db = make_db(tmp_path)
    mcp = FakeMcp()
    mcp.live_shapes = True
    seed_ot_task(
        mcp,
        "ot-100",
        "Live OT task",
        description="Full OT description",
        assignee="MyAgent",
        priority=1,
    )
    api = install_kanban_api(monkeypatch, db)
    summary = run_sync(tmp_path, mcp, db)
    assert summary["ot_created"] == 1
    assert summary["errors"] == []
    calls = api.tool_calls("create_task")
    assert len(calls) == 1
    assert calls[0]["title"] == "Live OT task"
    assert calls[0]["assignee"] == "default"
    assert calls[0]["priority"] == sync.ot_priority_to_hermes(1)
    entry = load_state(tmp_path)["tasks"]["default:hcard-1"]
    assert entry["ot_id"] == "ot-100"
    assert entry["snap"]["assignee"] == "MyAgent"
    assert entry["hsnap"]["assignee"] == "default"


def test_ot_create_from_live_list_row_agent_a_assignee(tmp_path, monkeypatch):
    db = make_db(tmp_path)
    mcp = FakeMcp()
    mcp.live_shapes = True
    seed_ot_task(mcp, "ot-agent_a", "AgentA OT task", assignee="AgentA")
    api = install_kanban_api(monkeypatch, db)
    summary = run_sync(tmp_path, mcp, db)
    assert summary["ot_created"] == 1
    calls = api.tool_calls("create_task")
    assert len(calls) == 1
    assert calls[0]["assignee"] == "agent_a"
    entry = load_state(tmp_path)["tasks"]["default:hcard-1"]
    assert entry["snap"]["assignee"] == "AgentA"
    assert entry["hsnap"]["assignee"] == "agent_a"


def test_ot_comments_from_live_get_task_payload_once(tmp_path, monkeypatch):
    db, mcp, api, ot_id = seed_mapped_card(tmp_path, monkeypatch, live_shapes=True)
    cid = "7f1a0c1e-8a52-4d4a-9e7a-0d0e2a6f1b11"
    mcp.seed_comment(ot_id, "Please check live", author="MyAgent", cid=cid)
    mcp.seed_comment(
        ot_id,
        "Working: agent_a",
        author="MyAgent",
        cid="3b2c5f7e-1a2b-4c3d-8e9f-0a1b2c3d4e5f",
    )
    summary = run_sync(tmp_path, mcp, db)
    assert summary["ot_commented"] == 1
    assert api.tool_calls("add_comment") == [
        {
            "task_id": "t_abc",
            "author": "opentodo",
            "body": "[OpenTodo] MyAgent: Please check live",
        }
    ]
    entry = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert cid in entry["ot_seen_comments"]
    summary2 = run_sync(tmp_path, mcp, db)
    assert summary2["ot_commented"] == 0
    assert len(api.tool_calls("add_comment")) == 1


def test_stale_ot_pending_assignee_cleared_without_reassign(tmp_path, monkeypatch):
    db, mcp, api, ot_id = seed_mapped_card(tmp_path, monkeypatch, live_shapes=True)
    state = load_state(tmp_path)
    state["tasks"]["default:t_abc"]["ot_pending"] = {
        "kind": "assignee",
        "attempts": 1,
        "next_retry_at": 0,
        "last_error": "card is running",
    }
    (tmp_path / "state.json").write_text(json.dumps(state), "utf-8")
    summary = run_sync(tmp_path, mcp, db)
    assert summary["ot_updated"] == 0
    assert api.tool_calls("reassign_task") == []
    assert api.tool_calls("edit_task") == []
    entry2 = load_state(tmp_path)["tasks"]["default:t_abc"]
    assert "ot_pending" not in entry2
