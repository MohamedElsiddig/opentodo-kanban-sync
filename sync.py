"""OpenTodo kanban mirror core.

Hermes kanban is the source of truth. Forward: the Hermes kanban board DB is
read (read-only SQLite) and mirrored to the OpenTodo project ``Kanban`` in
workspace ``Agents``. Reverse (optional, ``reverse_sync``): a mirrored OpenTodo
task completed on the OpenTodo side completes its Hermes card through the
supported Hermes kanban API (never a raw SQL write). No exception ever escapes
into a kanban hook (every entry point is wrapped in ``try/except``).

Stdlib only (urllib + sqlite3); the reverse-side Hermes API is imported lazily.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Optional

PLUGIN_DIR = Path(__file__).resolve().parent
PLUGIN_NAME = "opentodo-kanban-sync"

STATUS_TO_COLUMN = {
    "triage": "todo",
    "todo": "todo",
    "ready": "todo",
    "scheduled": "todo",
    "running": "in_progress",
    "review": "in_progress",
    "blocked": "in_progress",
    "done": "done",
}

COLUMN_SECTION_KEY = {
    "todo": "section_todo",
    "in_progress": "section_in_progress",
    "done": "section_done",
}

MCP_PROTOCOL_VERSION = "2025-03-26"
DEFAULT_ASSIGNEE_MAP = {
    "default": "Jarvis",
    "alfred": "Alfred",
    "scout": "Scout",
    "scribe": "Scribe",
    "tutor": "Tutor",
}
DEFAULTS_FALLBACK = {
    "enabled": True,
    "mcp_url": "https://todo.internal/mcp",
    "token_env": "MCP_OPENTODO_API_KEY",
    "workspace": "Agents",
    "project_name": "Kanban",
    "project_id": "",
    "section_todo": "To do",
    "section_in_progress": "In progress",
    "section_done": "Done",
    "assignee_map": DEFAULT_ASSIGNEE_MAP,
    "board": "default",
    "state_file": "",
    "log_file": "",
    "budget_seconds": 8.0,
    "request_timeout": 4.0,
    "max_tasks_per_tick": 25,
    "complete_on_done": False,
    "reverse_sync": True,
}

MAX_SEEN_COMMENT_MARKERS = 80
SECRET_PATTERNS = [
    re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._\-]{12,}"),
    re.compile(r"(?i)\b(?:api[_-]?key|token|secret|password|passwd|authorization)\b\s*[:=]\s*\S+"),
    re.compile(r"\bsk-[A-Za-z0-9_\-]{12,}"),
    re.compile(r"\b[A-Za-z0-9_\-]{32,}\b"),
]


# --------------------------------------------------------------------------
# config / paths / secrets
# --------------------------------------------------------------------------
def hermes_root() -> Path:
    """Root holding the shared kanban DB and the default profile .env."""
    env = os.environ.get("HERMES_KANBAN_HOME", "").strip()
    if env:
        return Path(env).expanduser()
    return Path.home() / ".hermes"


def data_dir() -> Path:
    return hermes_root() / "plugin-data" / PLUGIN_NAME


def load_defaults(plugin_dir: Path = PLUGIN_DIR) -> dict:
    cfg = dict(DEFAULTS_FALLBACK)
    cfg["assignee_map"] = dict(DEFAULT_ASSIGNEE_MAP)
    try:
        raw = json.loads((Path(plugin_dir) / "config.defaults.json").read_text("utf-8"))
        if isinstance(raw, dict):
            cfg.update(raw)
    except Exception:
        pass
    return cfg


def normalize_config(cfg: Optional[dict]) -> dict:
    out = load_defaults()
    for key, value in (cfg or {}).items():
        if value is not None:
            out[key] = value
    if not isinstance(out.get("assignee_map"), dict):
        out["assignee_map"] = dict(DEFAULT_ASSIGNEE_MAP)
    out["assignee_map"] = {str(k).strip().lower(): str(v).strip() for k, v in out["assignee_map"].items() if str(k).strip() and str(v).strip()}
    return out


def state_path_for(cfg: dict) -> Path:
    raw = str(cfg.get("state_file") or "").strip()
    return Path(raw).expanduser() if raw else data_dir() / "state.json"


def log_path_for(cfg: dict) -> Path:
    raw = str(cfg.get("log_file") or "").strip()
    return Path(raw).expanduser() if raw else data_dir() / "sync.log"


def log_line(cfg: dict, message: str) -> None:
    try:
        path = log_path_for(cfg)
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > 1_000_000:
            path.write_text("", "utf-8")
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S")
        with path.open("a", encoding="utf-8") as fh:
            fh.write(f"{stamp} {message}\n")
    except Exception:
        pass


def _parse_env_file(path: Path, name: str) -> str:
    try:
        for line in path.read_text("utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[len("export "):].strip()
            if "=" not in line:
                continue
            key, _, value = line.partition("=")
            if key.strip() != name:
                continue
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                value = value[1:-1]
            return value.strip()
    except Exception:
        return ""
    return ""


def read_token(cfg: dict) -> str:
    name = str(cfg.get("token_env") or "MCP_OPENTODO_API_KEY").strip()
    token = (os.environ.get(name) or "").strip()
    if token:
        return token
    candidates = [Path.home() / ".hermes" / ".env", hermes_root() / ".env"]
    hermes_home = os.environ.get("HERMES_HOME", "").strip()
    if hermes_home:
        candidates.insert(0, Path(hermes_home).expanduser() / ".env")
    for path in candidates:
        token = _parse_env_file(path, name)
        if token:
            return token
    return ""


def redact(text: str, token: str = "") -> str:
    out = str(text or "")
    if token and len(token) >= 8:
        out = out.replace(token, "[redacted]")
    for pattern in SECRET_PATTERNS:
        out = pattern.sub(lambda m: "[redacted]", out)
    return out


def excerpt(text: Any, limit: int, token: str = "") -> str:
    clean = redact(str(text or ""), token)
    clean = re.sub(r"\s+", " ", clean).strip()
    if len(clean) <= limit:
        return clean
    return clean[: max(0, limit - 1)].rstrip() + "…"


def canonical_assignee(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip().lower()
    return text or None


def deterministic_uuid(*parts: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "hermes-kanban-sync:" + ":".join(parts)))


# --------------------------------------------------------------------------
# MCP client
# --------------------------------------------------------------------------
class McpError(RuntimeError):
    def __init__(self, message: str, *, code: Any = None, auth: bool = False,
                 payload: Optional[dict] = None, budget: bool = False):
        super().__init__(message)
        self.code = code
        self.auth = auth
        self.payload = payload or {}
        self.budget = budget


class McpClient:
    """Minimal JSON-RPC 2.0 client for the OpenTodo MCP endpoint."""

    def __init__(self, url: str, token: str, *, timeout: float = 4.0,
                 deadline: Optional[float] = None):
        self.url = url
        self.token = token
        self.timeout = float(timeout or 4.0)
        self.deadline = deadline
        self._id = 0
        self._initialized = False

    def _request_timeout(self) -> float:
        if self.deadline is None:
            return self.timeout
        remaining = self.deadline - time.monotonic()
        if remaining <= 0.2:
            raise McpError("sync budget exhausted", code="budget", budget=True)
        return max(0.3, min(self.timeout, remaining))

    def _rpc(self, method: str, params: Optional[dict]) -> dict:
        self._id += 1
        body: dict = {"jsonrpc": "2.0", "id": self._id, "method": method}
        if params is not None:
            body["params"] = params
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": MCP_PROTOCOL_VERSION,
            "User-Agent": "hermes-opentodo-kanban-sync/0.2.1",
        }
        req = urllib.request.Request(
            self.url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self._request_timeout()) as resp:
                raw = resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            raise McpError(f"HTTP {exc.code}", code=exc.code, auth=exc.code in (401, 403))
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise McpError(f"transport error: {exc}", code="transport")
        payload = _parse_rpc_body(raw)
        if isinstance(payload, dict) and payload.get("error"):
            err = payload["error"]
            raise McpError(f"MCP error: {err.get('message') if isinstance(err, dict) else err}", code="rpc")
        return payload.get("result", {}) if isinstance(payload, dict) else {}

    def _ensure_initialized(self) -> None:
        if self._initialized:
            return
        self._rpc("initialize", {
            "protocolVersion": MCP_PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": PLUGIN_NAME, "version": "0.2.1"},
        })
        self._initialized = True

    def call_tool(self, name: str, arguments: dict) -> dict:
        self._ensure_initialized()
        result = self._rpc("tools/call", {"name": name, "arguments": arguments})
        structured = result.get("structuredContent")
        if not isinstance(structured, dict):
            text = ""
            for part in result.get("content") or []:
                if isinstance(part, dict) and part.get("type") == "text":
                    text += str(part.get("text") or "")
            try:
                structured = json.loads(text) if text.strip() else {}
            except Exception:
                structured = {}
            if not isinstance(structured, dict):
                structured = {}
        if result.get("isError"):
            message = structured.get("message") or structured.get("error") or "tool error"
            raise McpError(str(message), code=structured.get("error"), payload=structured,
                           auth="unauthorized" in str(message).lower() or structured.get("error") in ("unauthorized", "auth"))
        return structured


# --------------------------------------------------------------------------
# "the OpenTodo task is gone" detection
# --------------------------------------------------------------------------
# Errors that mean the mapped OpenTodo task no longer exists for us (deleted,
# trashed, or not visible to this token). These are PERMANENT: retrying the same
# ot_id can never succeed. Transient failures (HTTP 5xx, 429 rate limit,
# transport/timeout, budget, auth) must keep the entry pending and retry.
ABSENT_ERROR_CODES = {"not_found", "no_such_task", "task_not_found", "gone", "deleted"}
_ABSENT_MESSAGE_RE = re.compile(
    r"(?i)(no such task|task not found|not found|does not exist|no longer exists|"
    r"has been deleted|unknown, deleted)"
)
_TRANSIENT_MESSAGE_RE = re.compile(
    r"(?i)(rate.?limit|too many requests|timeout|timed out|\b429\b|\b50[0234]\b|"
    r"transport error|temporar|unavailable)"
)


def is_absent_error(exc: Exception) -> bool:
    """True only when ``exc`` clearly means the OpenTodo task itself is absent."""
    if not isinstance(exc, McpError):
        return False
    if exc.auth or exc.budget:
        return False
    code = exc.code
    payload = exc.payload if isinstance(exc.payload, dict) else {}
    pcode = str(payload.get("error") or "").strip().lower()
    if code == 404 or code == 410 or str(code or "").strip().lower() in ABSENT_ERROR_CODES:
        return True
    if pcode in ABSENT_ERROR_CODES:
        return True
    if isinstance(code, int) and code >= 500:
        return False
    text = str(exc)
    if _TRANSIENT_MESSAGE_RE.search(text):
        return False
    return bool(_ABSENT_MESSAGE_RE.search(text))


def _parse_rpc_body(raw: str) -> Any:
    text = (raw or "").strip()
    if not text:
        raise McpError("empty response", code="empty")
    try:
        return json.loads(text)
    except Exception:
        pass
    # text/event-stream: pick the last JSON data line
    last: Any = None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("data:"):
            candidate = line[5:].strip()
            if not candidate:
                continue
            try:
                last = json.loads(candidate)
            except Exception:
                continue
    if last is None:
        raise McpError("unparseable MCP response", code="parse")
    return last


# --------------------------------------------------------------------------
# state store (atomic, flock-guarded)
# --------------------------------------------------------------------------
def _empty_state() -> dict:
    return {"version": 1, "project": {}, "tasks": {}, "meta": {"warned": {}}}


class StateStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.lock_path = self.path.with_suffix(self.path.suffix + ".lock")
        self._fh = None

    def acquire(self, wait: float = 1.5) -> bool:
        try:
            self.lock_path.parent.mkdir(parents=True, exist_ok=True)
            self._fh = open(self.lock_path, "a+")
        except Exception:
            return False
        deadline = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    self.release()
                    return False
                time.sleep(0.05)
            except Exception:
                self.release()
                return False

    def release(self) -> None:
        if self._fh is not None:
            try:
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
            try:
                self._fh.close()
            except Exception:
                pass
            self._fh = None

    def load(self) -> dict:
        try:
            raw = json.loads(self.path.read_text("utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("bad state")
        except Exception:
            raw = _empty_state()
        raw.setdefault("version", 1)
        raw.setdefault("project", {})
        raw.setdefault("tasks", {})
        meta = raw.setdefault("meta", {})
        if not isinstance(meta.get("warned"), dict):
            meta["warned"] = {}
        return raw

    def save(self, state: dict) -> None:
        tmp = self.path.with_suffix(self.path.suffix + f".tmp.{os.getpid()}")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1, sort_keys=True), "utf-8")
        os.replace(tmp, self.path)


# --------------------------------------------------------------------------
# Hermes kanban DB (read-only)
# --------------------------------------------------------------------------
def board_db_path(board: str, cfg: Optional[dict] = None) -> Path:
    pinned = os.environ.get("HERMES_KANBAN_DB", "").strip()
    if pinned:
        return Path(pinned).expanduser()
    root = hermes_root()
    slug = (board or "default").strip() or "default"
    if slug == "default":
        return root / "kanban.db"
    return root / "kanban" / "boards" / slug / "kanban.db"


def _open_ro(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2.0)
    conn.row_factory = sqlite3.Row
    return conn


def read_cards(db_path: Path, task_id: Optional[str] = None) -> list[dict]:
    conn = _open_ro(db_path)
    try:
        if task_id:
            rows = conn.execute(
                "SELECT id, title, body, status, assignee, priority, result, completed_at,"
                " created_at, current_run_id FROM tasks WHERE id = ?", (task_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, title, body, status, assignee, priority, result, completed_at,"
                " created_at, current_run_id FROM tasks WHERE status != 'archived'"
                " ORDER BY created_at ASC",
            ).fetchall()
        cards = []
        for row in rows:
            card = dict(row)
            if card.get("status") == "archived":
                continue
            cards.append(card)
        return cards
    finally:
        conn.close()


def read_comments(db_path: Path, task_id: str, after_id: int = 0) -> list[dict]:
    conn = _open_ro(db_path)
    try:
        rows = conn.execute(
            "SELECT id, author, body FROM task_comments WHERE task_id = ? AND id > ?"
            " ORDER BY id ASC", (task_id, int(after_id or 0)),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def read_latest_event_payload(db_path: Path, task_id: str, kind: str) -> dict:
    conn = _open_ro(db_path)
    try:
        row = conn.execute(
            "SELECT payload FROM task_events WHERE task_id = ? AND kind = ? ORDER BY id DESC LIMIT 1",
            (task_id, kind),
        ).fetchone()
        if not row:
            return {}
        try:
            data = json.loads(row["payload"] or "{}")
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}
    finally:
        conn.close()


def block_reason(db_path: Path, card: dict) -> str:
    payload = read_latest_event_payload(db_path, card["id"], "blocked")
    reason = str(payload.get("reason") or "").strip()
    if reason:
        return reason
    return str(card.get("result") or "").strip()


def completion_summary(db_path: Path, card: dict) -> str:
    result = str(card.get("result") or "").strip()
    if result:
        return result
    payload = read_latest_event_payload(db_path, card["id"], "completed")
    summary = str(payload.get("summary") or "").strip()
    if summary:
        return summary
    payload = read_latest_event_payload(db_path, card["id"], "worker_result")
    return str(payload.get("summary") or payload.get("result") or "").strip()


def build_description(card: dict, token: str = "") -> str:
    body = excerpt(card.get("body") or "", 800, token)
    tail = f"Hermes card {card['id']}"
    return f"{body}\n\n{tail}" if body else tail


# --------------------------------------------------------------------------
# sync engine
# --------------------------------------------------------------------------
class SyncEngine:
    def __init__(self, cfg: dict, *, client: Any = None, db_path: Optional[Path] = None,
                 state_path: Optional[Path] = None, deadline: Optional[float] = None,
                 token: Optional[str] = None, complete_card: Any = None):
        self.cfg = normalize_config(cfg)
        self.token = token if token is not None else read_token(self.cfg)
        self.db_path = Path(db_path) if db_path else None
        self.state_store = StateStore(Path(state_path) if state_path else state_path_for(self.cfg))
        self.deadline = deadline if deadline is not None else time.monotonic() + float(self.cfg.get("budget_seconds") or 8.0)
        self.client = client if client is not None else McpClient(
            str(self.cfg["mcp_url"]), self.token,
            timeout=float(self.cfg.get("request_timeout") or 4.0), deadline=self.deadline,
        )
        # Reverse-sync completion hook: (board, task_id, result_text, metadata) -> (ok, reason).
        # Default goes through the supported Hermes kanban API; tests inject a stub.
        self.complete_card = complete_card if complete_card is not None else self._complete_hermes_card
        self.summary: dict = {"created": 0, "moved": 0, "commented": 0, "completed": 0,
                              "pending": 0, "skipped": 0, "errors": [], "gone": 0,
                              "reverse_completed": 0, "reverse_pending": 0, "reverse_noop": 0}
        self._warned_logged: set = set()

    # ---- helpers -----------------------------------------------------------
    def _log(self, message: str) -> None:
        log_line(self.cfg, message)

    def _warn_once(self, state: dict, flag: str, message: str) -> None:
        warned = state.setdefault("meta", {}).setdefault("warned", {})
        if not warned.get(flag):
            warned[flag] = int(time.time())
            self._log(message)

    def _budget_left(self) -> float:
        return self.deadline - time.monotonic()

    def _section_name(self, column: str) -> str:
        return str(self.cfg.get(COLUMN_SECTION_KEY.get(column, "section_todo")) or "To do")

    def _assignee_for(self, profile: Optional[str]) -> Optional[str]:
        if not profile:
            return None
        return self.cfg["assignee_map"].get(profile)

    def _save(self, state: dict) -> None:
        self.state_store.save(state)

    # ---- project / sections ------------------------------------------------
    def resolve_project(self, state: dict, client: Any) -> dict:
        cached = state.get("project") or {}
        wanted_id = str(self.cfg.get("project_id") or "").strip()
        workspace = str(self.cfg.get("workspace") or "Agents")
        name = str(self.cfg.get("project_name") or "Kanban")
        if (cached.get("id") and cached.get("workspace") == workspace
                and (not wanted_id or cached.get("id") == wanted_id)
                and cached.get("name", name) == name):
            sections = cached.get("sections") or {}
            if all(self._section_name(c) in sections for c in ("todo", "in_progress", "done")):
                return cached
        res = client.call_tool("list_projects", {"workspace": workspace})
        projects = res.get("projects") or []
        match = None
        for proj in projects:
            if not isinstance(proj, dict):
                continue
            pname = str(((proj.get("untrusted_text") or {}).get("name")) or "").strip()
            if wanted_id and proj.get("id") == wanted_id:
                match = proj
                break
            if not wanted_id and pname == name:
                match = proj
                break
        if not match:
            raise McpError(f"OpenTodo project {wanted_id or (workspace + '/' + name)!r} not found")
        sections: dict = {}
        for sec in match.get("sections") or []:
            if isinstance(sec, dict):
                sec_name = str(((sec.get("untrusted_text") or {}).get("name")) or "").strip()
                if sec_name and sec.get("id"):
                    sections[sec_name] = sec["id"]
        missing = [self._section_name(c) for c in ("todo", "in_progress", "done") if self._section_name(c) not in sections]
        if missing:
            raise McpError(f"OpenTodo project {match.get('id')} is missing sections: {', '.join(missing)}")
        resolved = {
            "id": match.get("id"),
            "name": name,
            "workspace": workspace,
            "workspace_id": match.get("workspace_id"),
            "sections": sections,
            "resolved_at": int(time.time()),
        }
        state["project"] = resolved
        self._save(state)
        return resolved

    # ---- adoption after state loss -----------------------------------------
    def _adopt_index(self, client: Any, project_id: str, state: dict) -> dict:
        """title -> OpenTodo task id for mirror tasks already in OpenTodo but not in state."""
        used = {str(entry.get("ot_id")) for entry in state.get("tasks", {}).values() if entry.get("ot_id")}
        res = client.call_tool("list_tasks", {"project_id": project_id, "include_completed": True, "limit": 200})
        by_title: dict = {}
        for task in res.get("tasks") or []:
            if not isinstance(task, dict):
                continue
            tid = task.get("id")
            title = str(((task.get("untrusted_text") or {}).get("title")) or "").strip()
            if tid and title and tid not in used:
                by_title.setdefault(title, []).append(tid)
        return {title: ids[0] for title, ids in by_title.items() if len(ids) == 1}

    # ---- single card -------------------------------------------------------
    def _card_changed_since_gone(self, entry: dict, card: dict) -> bool:
        """Has the Hermes card changed since its mirrored OpenTodo task vanished?

        A deleted OpenTodo task is NOT recreated on its own: the card is skipped
        for as long as it is unchanged. Only a real Hermes-side change (status
        transition, title edit, or a new Hermes comment) justifies rebuilding the
        mirror as a fresh OpenTodo task.
        """
        if str(card.get("status") or "") != str(entry.get("gone_status") or ""):
            return True
        if str(card.get("title") or "") != str(entry.get("gone_title") or ""):
            return True
        try:
            if read_comments(self.db_path, card["id"], int(entry.get("last_comment_id") or 0)):
                return True
        except Exception:
            pass
        return False

    def _card_needs_sync(self, entry: Optional[dict], card: dict, column: str) -> bool:
        if entry is None or not entry.get("ot_id"):
            return True
        if entry.get("gone"):
            # Mirrored OpenTodo task was deleted/trashed: stop retrying it and
            # only rebuild the mirror if the Hermes card itself changed.
            return self._card_changed_since_gone(entry, card)
        if entry.get("pending"):
            return True
        if entry.get("last_status") != card.get("status"):
            return True
        if entry.get("section") != self._section_name(column):
            return True
        if card.get("status") == "done" and self.cfg.get("complete_on_done") and not entry.get("completed"):
            return True
        if card.get("status") == "blocked":
            reason = block_reason(self.db_path, card) or "no reason recorded"
            digest = hashlib.sha1(reason.encode("utf-8", "replace")).hexdigest()[:12]
            if f"blocked:{digest}" not in set(entry.get("seen") or []):
                return True
        try:
            comments = read_comments(self.db_path, card["id"], int(entry.get("last_comment_id") or 0))
            if comments:
                return True
        except Exception:
            pass
        return False

    def sync_card(self, state: dict, project: dict, adopt_index: dict, card: dict, board: str) -> None:
        cfg = self.cfg
        token = self.token
        task_id = str(card["id"])
        key = f"{board}:{task_id}"
        entry = state.setdefault("tasks", {}).get(key)
        if entry is None:
            entry = {"ot_id": None, "status": None, "section": None, "seen": [],
                     "last_comment_id": 0, "pending": False}
            state["tasks"][key] = entry
        status = str(card.get("status") or "").strip()
        if status == "archived":
            self.summary["skipped"] += 1
            return
        column = STATUS_TO_COLUMN.get(status, "todo")
        section_name = self._section_name(column)
        section_id = project["sections"].get(section_name)
        project_id = project["id"]
        profile = canonical_assignee(card.get("assignee"))
        ot_assignee = self._assignee_for(profile)
        title = excerpt(card.get("title") or "(untitled)", 500, token) or "(untitled)"

        # A mapped OpenTodo task that was deleted/trashed stays gone: the card is
        # skipped while unchanged. When the Hermes card itself changed, drop the
        # dead mapping (fresh markers + a new client_request_id) and rebuild the
        # mirror below as a brand-new OpenTodo task.
        if entry.get("gone"):
            if not self._card_changed_since_gone(entry, card):
                self.summary["skipped"] += 1
                return
            entry["ot_id"] = None
            entry["section"] = None
            entry["last_status"] = None
            entry["seen"] = []
            entry["last_comment_id"] = 0
            entry["recreated"] = int(entry.get("recreated") or 0) + 1
            for flag in ("completed", "gone", "gone_at", "gone_status", "gone_title"):
                entry.pop(flag, None)
            self._save(state)

        try:
            # 1) create (idempotent: deterministic client_request_id + state + adoption)
            if not entry.get("ot_id"):
                adopted = adopt_index.get(title)
                if adopted:
                    entry["ot_id"] = adopted
                    entry["adopted"] = True
                    self._save(state)
                else:
                    item = {
                        "project_id": project_id,
                        "section_id": section_id,
                        "title": title,
                        "description": build_description(card, token),
                    }
                    if ot_assignee:
                        item["assignee"] = ot_assignee
                    request_id = f"hermes-kanban-{board}-{task_id}"
                    if entry.get("recreated"):
                        request_id = f"{request_id}-r{int(entry['recreated'])}"
                    request_id = request_id[:100]
                    res = self.client.call_tool(
                        "create_tasks", {"client_request_id": request_id, "items": [item]},
                    )
                    results = res.get("results") or []
                    ot_id = results[0].get("id") if results and isinstance(results[0], dict) else None
                    if not ot_id:
                        raise McpError("create_tasks returned no task id", code="create")
                    entry["ot_id"] = ot_id
                    entry["section"] = section_name
                    entry["title"] = title
                    entry["assignee"] = ot_assignee
                    self.summary["created"] += 1
                    self._save(state)
            ot_id = str(entry["ot_id"])

            # 2) move between sections when the column changed
            if entry.get("section") != section_name:
                self.client.call_tool(
                    "move_tasks",
                    {"ids": [ot_id], "project_id": project_id, "section_id": section_id},
                )
                entry["section"] = section_name
                self.summary["moved"] += 1
                self._save(state)

            # 3) comments: mirrored Hermes comments + status transitions (deduped)
            posts: list[tuple[str, str]] = []
            last_comment_id = int(entry.get("last_comment_id") or 0)
            for comment in read_comments(self.db_path, task_id, last_comment_id):
                author = str(comment.get("author") or "worker")
                text = excerpt(comment.get("body") or "", 1500, token)
                posts.append((f"comment:{comment['id']}", f"**{author}**: {text}"))
            prev_status = entry.get("last_status")
            if status == "running" and prev_status != "running":
                posts.append(("status:running", f"Working: {profile or 'agent'}"))
            if status == "blocked":
                reason = block_reason(self.db_path, card) or "no reason recorded"
                digest = hashlib.sha1(reason.encode("utf-8", "replace")).hexdigest()[:12]
                posts.append((f"blocked:{digest}", f"Blocked: {excerpt(reason, 600, token)}"))
            if status == "review" and prev_status != "review":
                posts.append(("status:review", "Review: ready for review"))
            if status == "done" and prev_status != "done":
                detail = excerpt(completion_summary(self.db_path, card), 600, token)
                posts.append(("status:done", f"Completed: {detail}" if detail else "Completed"))
            if not ot_assignee:
                who = profile or "unassigned"
                posts.append((f"unmapped:{who}", f"Profile: {who} (no OpenTodo agent account; task left unassigned)"))

            seen = [str(m) for m in (entry.get("seen") or [])]
            seen_set = set(seen)
            for marker, body in posts:
                if marker in seen_set:
                    continue
                comment_id = deterministic_uuid(board, task_id, marker)
                try:
                    self.client.call_tool(
                        "add_comment",
                        {"task_id": ot_id, "body": body[:10000], "id": comment_id},
                    )
                except McpError as exc:
                    # deterministic id already used -> the comment is already mirrored
                    if not (isinstance(exc.payload, dict) and exc.payload.get("error") == "conflict"):
                        raise
                seen.append(marker)
                seen_set.add(marker)
                if marker.startswith("comment:"):
                    try:
                        entry["last_comment_id"] = max(last_comment_id, int(marker.split(":", 1)[1]))
                        last_comment_id = entry["last_comment_id"]
                    except Exception:
                        pass
                self.summary["commented"] += 1
                self._save(state)
            # trim only mirrored-comment markers so structural markers are never re-posted
            comment_markers = [m for m in seen if m.startswith("comment:")]
            if len(comment_markers) > MAX_SEEN_COMMENT_MARKERS:
                drop = set(comment_markers[: len(comment_markers) - MAX_SEEN_COMMENT_MARKERS])
                seen = [m for m in seen if m not in drop]
            entry["seen"] = seen

            # 4) done: optional complete_tasks (default off; completed tasks leave the open board listing)
            if status == "done" and self.cfg.get("complete_on_done") and not entry.get("completed"):
                self.client.call_tool("complete_tasks", {"ids": [ot_id]})
                entry["completed"] = True
                self.summary["completed"] += 1
                self._save(state)

            entry["last_status"] = status
            entry["status"] = status
            entry["section"] = section_name
            entry["assignee"] = ot_assignee
            entry["pending"] = False
            entry.pop("last_error", None)
            entry["synced_at"] = int(time.time())
            self._save(state)
        except McpError as exc:
            if exc.auth:
                raise
            if entry.get("ot_id") and is_absent_error(exc):
                # The mapped OpenTodo task is gone for good (deleted/trashed):
                # mark it gone, clear pending, never retry that ot_id again.
                self._mark_gone(state, entry, card, exc)
                if exc.budget:
                    raise
                return
            self._mark_pending(state, entry, exc)
            if exc.budget:
                raise
        except Exception as exc:  # noqa: BLE001 - never escape
            self._mark_pending(state, entry, exc)

    def _mark_gone(self, state: dict, entry: dict, card: dict, exc: Exception) -> None:
        """Permanently retire a state entry whose OpenTodo task no longer exists.

        Why: a mapped ``ot_id`` that was deleted/trashed in OpenTodo can never
        accept another move/comment/complete, so retrying it looped forever
        (``pending=2 errors=['no such task ...']`` on every gateway tick).
        Marking ``gone`` clears ``pending`` and stops the retry. The mirror is
        not recreated merely because the OpenTodo task disappeared — only a
        Hermes-side change (status, title, new comment) rebuilds it, see
        ``sync_card``/``_card_changed_since_gone``. A card already ``done`` also
        gets ``completed: true`` so nothing tries to complete the dead task.
        """
        entry["gone"] = True
        entry["gone_at"] = int(time.time())
        entry["gone_status"] = str(card.get("status") or "")
        entry["gone_title"] = str(card.get("title") or "")
        entry["pending"] = False
        entry.pop("last_error", None)
        if str(card.get("status") or "") == "done":
            entry["completed"] = True
        self.summary["gone"] = self.summary.get("gone", 0) + 1
        self._save(state)
        self._log(
            f"ot task {entry.get('ot_id')} is gone in OpenTodo ({excerpt(exc, 120, self.token)}); "
            f"marked gone, no longer retrying"
        )

    def _mark_pending(self, state: dict, entry: dict, exc: Exception) -> None:
        entry["pending"] = True
        entry["last_error"] = str(exc)[:200]
        self.summary["pending"] += 1
        if len(self.summary["errors"]) < 5:
            self.summary["errors"].append(str(exc)[:160])
        self._save(state)

    # ---- reverse sync: OpenTodo-side done -> Hermes card complete ----------
    def _completed_ot_tasks(self, project_id: str) -> dict:
        """OpenTodo task id -> completed_at for completed tasks in the mirror project."""
        done: dict = {}
        cursor: Optional[str] = None
        for _ in range(10):
            args: dict = {"project_id": project_id, "include_completed": True, "limit": 200}
            if cursor:
                args["cursor"] = cursor
            res = self.client.call_tool("list_tasks", args)
            for task in res.get("tasks") or []:
                if not isinstance(task, dict):
                    continue
                tid = str(task.get("id") or "")
                if tid and task.get("completed"):
                    done[tid] = task.get("completed_at")
            cursor = res.get("next_cursor")
            if not cursor or self._budget_left() <= 1.0:
                break
        return done

    def _complete_hermes_card(self, board: str, task_id: str,
                              result_text: str, metadata: dict) -> tuple[bool, str]:
        """Complete a Hermes card via the supported kanban API (never raw SQL).

        Primary: ``hermes_cli.kanban_db.complete_task`` on a ``connect_closing``
        connection — the same call ``hermes kanban complete`` makes. Fallback when
        hermes_cli is not importable: the ``hermes kanban complete`` CLI.
        ``force`` is never passed; running cards are filtered out before this.
        """
        try:
            try:
                import hermes_cli.kanban_db as kb  # type: ignore
                import hermes_cli.kanban_db_connect as kbc  # type: ignore
            except ImportError:
                root = hermes_root() / "hermes-agent"
                if str(root) not in sys.path:
                    sys.path.insert(0, str(root))
                import hermes_cli.kanban_db as kb  # type: ignore
                import hermes_cli.kanban_db_connect as kbc  # type: ignore
        except Exception:
            kb = None  # type: ignore
            kbc = None  # type: ignore
        if kb is not None and kbc is not None:
            try:
                with kbc.connect_closing(db_path=self.db_path) as conn:
                    ok = kb.complete_task(
                        conn, task_id, result=result_text, summary=result_text,
                        metadata=metadata, force=False,
                    )
                if ok:
                    return True, "completed"
                return False, "refused by kanban API (status not completable or open parents)"
            except kb.LiveClaimError:
                return False, "live worker claim on the card"
            except kb.EmptyCompletionError as exc:
                return False, f"empty completion: {exc}"
            except Exception as exc:  # noqa: BLE001 - fall through to the CLI
                log_line(self.cfg, f"reverse: kanban API call failed ({type(exc).__name__}); trying CLI")
        exe = shutil.which("hermes")
        if not exe:
            return False, "hermes CLI not found"
        cmd = [exe, "kanban", "--board", str(board), "complete", task_id,
               "--result", result_text, "--summary", result_text,
               "--metadata", json.dumps(metadata, sort_keys=True)]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        except Exception as exc:  # noqa: BLE001
            return False, f"CLI error: {type(exc).__name__}: {exc}"
        if proc.returncode == 0:
            return True, "completed"
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()
        return False, (tail[-1] if tail else f"CLI exit {proc.returncode}")[:200]

    def reverse_pass(self, state: dict, project: dict, board: str) -> None:
        """Complete Hermes cards whose mirrored OpenTodo task was completed in OpenTodo.

        Direction guard: only cards whose Hermes status is not ``done`` are
        candidates; plugin-driven completions (``complete_on_done``) always leave
        the Hermes card ``done`` first, so they are marked ``rev_done`` no-op and
        never re-processed. Running cards are protected: the completion is
        deferred (``reverse_pending``) until the active worker claim is released —
        the plugin never completes a running card and never kills a worker.
        """
        if not self.cfg.get("reverse_sync", True):
            return
        if self.db_path is None or not self.db_path.exists():
            return
        now = int(time.time())
        changed = False
        cards_by_id = {str(c.get("id")): c for c in read_cards(self.db_path)}
        candidates: list[tuple[str, dict, str, dict]] = []
        prefix = f"{board}:"
        for key, entry in (state.get("tasks") or {}).items():
            if not isinstance(entry, dict) or not entry.get("ot_id"):
                continue
            if not str(key).startswith(prefix):
                continue
            if entry.get("rev_done") or entry.get("gone"):
                continue  # already closed, or its OpenTodo task was deleted
            task_id = str(key)[len(prefix):]
            card = cards_by_id.get(task_id)
            if card is None:
                continue  # archived or gone: nothing to complete
            status = str(card.get("status") or "").strip()
            if status in ("done", "archived"):
                # Already closed on the Hermes side (normal completion or a
                # plugin-driven complete_on_done). Never re-complete, never reopen.
                entry["rev_done"] = now
                entry["rev_done_reason"] = f"hermes_{status}"
                if entry.get("reverse_pending"):
                    entry["reverse_pending"] = False
                    entry.pop("reverse_pending_error", None)
                    entry.pop("reverse_pending_since", None)
                self.summary["reverse_noop"] += 1
                changed = True
                continue
            if status == "running":
                # Active worker claim: do not yank the card; retry once released.
                if not entry.get("reverse_pending"):
                    entry["reverse_pending"] = True
                    entry["reverse_pending_since"] = now
                    entry["reverse_pending_error"] = "hermes card is running; deferred"
                    self._log(f"reverse: {key} is running; OpenTodo completion deferred")
                    changed = True
                self.summary["reverse_pending"] += 1
                continue
            candidates.append((str(key), entry, task_id, card))
        if not candidates:
            if changed:
                self._save(state)
            return
        try:
            completed = self._completed_ot_tasks(str(project.get("id")))
        except McpError as exc:
            if exc.auth:
                raise
            self.summary["errors"].append(f"reverse list_tasks: {exc}"[:160])
            if changed:
                self._save(state)
            return
        for key, entry, task_id, _card in candidates:
            ot_id = str(entry["ot_id"])
            if ot_id not in completed:
                continue
            if self._budget_left() <= 0.3:
                break  # remaining cards are picked up on the next tick
            completed_at = completed.get(ot_id)
            stamp = f", {completed_at}" if completed_at else ""
            result_text = f"Completed in OpenTodo by Mohamed (mirrored task {ot_id}{stamp})"
            metadata = {
                "reverse_sync": True,
                "source": PLUGIN_NAME,
                "opentodo_task_id": ot_id,
                "opentodo_completed_at": completed_at,
            }
            try:
                _SUPPRESS_TASK_HOOKS.add(task_id)
                ok, reason = self.complete_card(board, task_id, result_text, metadata)
            except Exception as exc:  # noqa: BLE001 - never escape
                ok, reason = False, f"{type(exc).__name__}: {exc}"
            finally:
                _SUPPRESS_TASK_HOOKS.discard(task_id)
            if not ok:
                if not entry.get("reverse_pending"):
                    self._log(f"reverse: cannot complete {key} from OpenTodo yet ({reason}); will retry")
                entry["reverse_pending"] = True
                entry["reverse_pending_since"] = entry.get("reverse_pending_since") or now
                entry["reverse_pending_error"] = str(reason)[:160]
                self.summary["reverse_pending"] += 1
                changed = True
                self._save(state)
                continue
            entry["rev_done"] = now
            entry["rev_done_reason"] = "reverse_completed"
            entry["rev_result"] = result_text
            # Forward pass bookkeeping: the OT task is already completed by the
            # human, so do not call complete_tasks again, do not move it between
            # sections and do not post a duplicate Completed comment.
            entry["completed"] = True
            entry["last_status"] = "done"
            entry["status"] = "done"
            entry["section"] = self._section_name("done")
            seen = [str(m) for m in (entry.get("seen") or [])]
            if "status:done" not in seen:
                seen.append("status:done")
            entry["seen"] = seen
            entry["reverse_pending"] = False
            entry.pop("reverse_pending_error", None)
            entry.pop("reverse_pending_since", None)
            entry["pending"] = False
            entry["synced_at"] = now
            self.summary["reverse_completed"] += 1
            self._log(f"reverse: completed Hermes card {key} from OpenTodo task {ot_id}")
            changed = True
            self._save(state)
        if changed:
            self._save(state)

    # ---- reconcile pass ----------------------------------------------------
    def reconcile(self, board: Optional[str] = None, task_id: Optional[str] = None) -> dict:
        board = (board or str(self.cfg.get("board") or "default")).strip() or "default"
        if not self.cfg.get("enabled", True):
            return self.summary
        if not self.token:
            self._log_no_token()
            return self.summary
        if not self.state_store.acquire():
            self.summary["skipped"] += 1
            return self.summary
        try:
            state = self.state_store.load()
            db_path = self.db_path or board_db_path(board, self.cfg)
            self.db_path = db_path
            if not db_path.exists():
                self.summary["errors"].append(f"kanban db not found: {db_path}")
                return self.summary
            try:
                project = self.resolve_project(state, self.client)
            except McpError as exc:
                if exc.auth:
                    self._warn_auth(state, exc)
                    return self.summary
                self.summary["errors"].append(str(exc)[:160])
                self._log(f"board={board} project resolution failed: {exc}")
                return self.summary
            state.setdefault("meta", {}).setdefault("warned", {}).pop("missing_token", None)
            cards = read_cards(db_path, task_id)
            max_cards = max(1, int(self.cfg.get("max_tasks_per_tick") or 25))
            pending_cards = []
            for card in cards:
                key = f"{board}:{card['id']}"
                entry = state.get("tasks", {}).get(key)
                column = STATUS_TO_COLUMN.get(str(card.get("status") or ""), "todo")
                if self._card_needs_sync(entry, card, column):
                    pending_cards.append(card)
                else:
                    self.summary["skipped"] += 1
            pending_cards = pending_cards[:max_cards]
            adopt_index: dict = {}
            if any(not (state.get("tasks", {}).get(f"{board}:{c['id']}") or {}).get("ot_id") for c in pending_cards):
                adopt_index = self._adopt_index(self.client, project["id"], state)
            for card in pending_cards:
                if self._budget_left() <= 0.3:
                    self.summary["skipped"] += 1
                    continue
                key = f"{board}:{card['id']}"
                try:
                    self.sync_card(state, project, adopt_index, card, board)
                except McpError as exc:
                    if exc.auth:
                        self._warn_auth(state, exc)
                        break
                    if exc.budget:
                        entry = state.get("tasks", {}).get(key)
                        if entry is not None:
                            self._mark_pending(state, entry, exc)
                        break
                    entry = state.get("tasks", {}).get(key)
                    if entry is not None:
                        self._mark_pending(state, entry, exc)
                except Exception as exc:  # noqa: BLE001
                    entry = state.get("tasks", {}).get(key)
                    if entry is not None:
                        self._mark_pending(state, entry, exc)
            # Reverse pass (OpenTodo-side completion -> Hermes card complete) runs
            # after the forward pass so a card completed here is never re-synced
            # from the stale forward snapshot in the same tick.
            if self.cfg.get("reverse_sync", True) and self._budget_left() > 0.3:
                try:
                    self.reverse_pass(state, project, board)
                except McpError as exc:
                    if exc.auth:
                        self._warn_auth(state, exc)
                    else:
                        self.summary["errors"].append(f"reverse: {exc}"[:160])
                except Exception as exc:  # noqa: BLE001
                    self.summary["errors"].append(f"reverse: {type(exc).__name__}: {exc}"[:160])
            state.setdefault("meta", {})["last_run"] = int(time.time())
            self._save(state)
            if any(self.summary[k] for k in ("created", "moved", "commented", "completed", "pending",
                                             "gone", "reverse_completed", "reverse_pending")):
                self._log(
                    f"board={board} created={self.summary['created']} moved={self.summary['moved']} "
                    f"commented={self.summary['commented']} completed={self.summary['completed']} "
                    f"reverse_completed={self.summary['reverse_completed']} "
                    f"reverse_pending={self.summary['reverse_pending']} "
                    f"gone={self.summary['gone']} "
                    f"pending={self.summary['pending']} errors={self.summary['errors']}"
                )
            return self.summary
        finally:
            self.state_store.release()

    def _log_no_token(self) -> None:
        if "missing_token" in self._warned_logged:
            return
        self._warned_logged.add("missing_token")
        flagged = False
        try:
            if self.state_store.acquire():
                try:
                    state = self.state_store.load()
                    warned = state.setdefault("meta", {}).setdefault("warned", {})
                    if not warned.get("missing_token"):
                        warned["missing_token"] = int(time.time())
                        self._save(state)
                        flagged = True
                finally:
                    self.state_store.release()
        except Exception:
            flagged = True
        if flagged:
            self._log(f"token env {self.cfg.get('token_env')} is missing; mirror paused (no-op)")

    def _warn_auth(self, state: dict, exc: McpError) -> None:
        first = not (state.get("meta", {}).get("warned") or {}).get("auth_failed")
        self._warn_once(state, "auth_failed", f"OpenTodo MCP rejected the token ({exc}); mirror paused (no-op)")
        if first:
            self._save(state)


# --------------------------------------------------------------------------
# hook entry points (never raise into Hermes)
# --------------------------------------------------------------------------
def _safe_run(board: Optional[str] = None, task_id: Optional[str] = None) -> Optional[dict]:
    try:
        cfg = normalize_config(_CTX_CONFIG or load_defaults())
        if not cfg.get("enabled", True):
            return None
        engine = SyncEngine(cfg)
        return engine.reconcile(board=board, task_id=task_id)
    except McpError as exc:
        try:
            log_line(normalize_config(_CTX_CONFIG or load_defaults()), f"sync hook skipped: {exc}")
        except Exception:
            pass
    except Exception as exc:  # noqa: BLE001
        try:
            log_line(normalize_config(_CTX_CONFIG or load_defaults()), f"sync hook error: {type(exc).__name__}: {exc}")
        except Exception:
            pass
    return None


_CTX_CONFIG: Optional[dict] = None
# Task ids whose lifecycle hooks are being fired by the plugin's own reverse
# completion; the hook handler must not re-enter reconcile for them.
_SUPPRESS_TASK_HOOKS: set = set()


def handle_dispatch_tick(**kwargs: Any) -> None:
    try:
        _safe_run(board=kwargs.get("board") or None)
    except Exception:  # noqa: BLE001
        pass


def _handle_task_hook(kind: str, **kwargs: Any) -> None:
    try:
        task_id = kwargs.get("task_id")
        if not task_id or str(task_id) in _SUPPRESS_TASK_HOOKS:
            return
        _safe_run(board=kwargs.get("board") or None, task_id=str(task_id))
    except Exception:  # noqa: BLE001
        pass


def handle_claimed(**kwargs: Any) -> None:
    _handle_task_hook("claimed", **kwargs)


def handle_completed(**kwargs: Any) -> None:
    _handle_task_hook("completed", **kwargs)


def handle_blocked(**kwargs: Any) -> None:
    _handle_task_hook("blocked", **kwargs)


def handle_task_updated(**kwargs: Any) -> None:
    _handle_task_hook("updated", **kwargs)


# --------------------------------------------------------------------------
# manual CLI: python3 sync.py reconcile|status
# --------------------------------------------------------------------------
def _cli(argv: list[str]) -> int:
    cmd = argv[1] if len(argv) > 1 else "reconcile"
    cfg = normalize_config(load_defaults())
    if cmd == "status":
        store = StateStore(state_path_for(cfg))
        state = store.load()
        tasks = state.get("tasks") or {}
        print(json.dumps({
            "state_file": str(state_path_for(cfg)),
            "token_present": bool(read_token(cfg)),
            "project": state.get("project", {}).get("id"),
            "tracked_tasks": len(tasks),
            "pending": [k for k, v in tasks.items() if v.get("pending")],
            "last_run": (state.get("meta") or {}).get("last_run"),
        }, indent=1))
        return 0
    task_id = None
    board = None
    args = argv[2:]
    i = 0
    while i < len(args):
        if args[i] == "--task" and i + 1 < len(args):
            task_id = args[i + 1]
            i += 2
        elif args[i] == "--board" and i + 1 < len(args):
            board = args[i + 1]
            i += 2
        else:
            i += 1
    engine = SyncEngine(cfg)
    summary = engine.reconcile(board=board, task_id=task_id)
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli(sys.argv))
