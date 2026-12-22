"""OpenTodo kanban mirror core.

Hermes kanban is the source of truth. Forward: the Hermes kanban board DB is
read (read-only SQLite) and mirrored to a configured OpenTodo project in the
configured workspace. Reverse (optional, ``reverse_sync``): a mirrored OpenTodo
task completed on the OpenTodo side completes its Hermes card through the
supported Hermes kanban API (never a raw SQL write). No exception ever escapes
into a kanban hook (every entry point is wrapped in ``try/except``).

Stdlib only (urllib + sqlite3); the reverse-side Hermes API is imported lazily.
"""

from __future__ import annotations

import fcntl
import copy
import hashlib
import importlib.util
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

SECTION_KEYS = (
    "triage",
    "todo",
    "scheduled",
    "ready",
    "running",
    "blocked",
    "review",
    "done",
)
# archived cards live in Done.
STATUS_TO_SECTION_KEY = {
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
DEFAULT_SECTION_ORDER = [
    "Triage",
    "Todo",
    "Scheduled",
    "Ready",
    "Running",
    "Blocked",
    "Review",
    "Done",
]
_SECTION_RENAMES = {
    "To do": "Todo",
    "In progress": "In Progress",
    "In Progress": "Running",
    "Done": "Done",
}

MCP_PROTOCOL_VERSION = "2025-03-26"
DEFAULT_ASSIGNEE_MAP = {}
DEFAULTS_FALLBACK = {
    "enabled": True,
    "mcp_url": "",
    "token_env": "MCP_OPENTODO_API_KEY",
    "workspace": "",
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
    "section_order": list(DEFAULT_SECTION_ORDER),
    "assignee_map": DEFAULT_ASSIGNEE_MAP,
    "board": "default",
    "state_file": "",
    "log_file": "",
    "budget_seconds": 8.0,
    "request_timeout": 4.0,
    "max_tasks_per_tick": 25,
    "complete_on_done": False,
    "reverse_sync": True,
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

MAX_SEEN_MARKERS = 40
MAX_SEEN_COMMENT_MARKERS = 80
SECRET_PATTERNS = [
    re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._\-]{12,}"),
    re.compile(
        r"(?i)\b(?:api[_-]?key|token|secret|password|passwd|authorization)\b\s*[:=]\s*\S+"
    ),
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
    cfg["section_order"] = list(DEFAULT_SECTION_ORDER)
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
    out["assignee_map"] = {
        str(k).strip().lower(): str(v).strip()
        for k, v in out["assignee_map"].items()
        if str(k).strip() and str(v).strip()
    }
    order = out.get("section_order")
    if (
        not isinstance(order, list)
        or not order
        or not all(isinstance(item, str) and item.strip() for item in order)
    ):
        order = list(DEFAULT_SECTION_ORDER)
    out["section_order"] = [item.strip() for item in order]
    for key in SECTION_KEYS:
        fallback = str(DEFAULTS_FALLBACK[f"section_{key}"])
        out[f"section_{key}"] = str(out.get(f"section_{key}") or "").strip() or fallback
    return out


def state_path_for(cfg: dict) -> Path:
    raw = str(cfg.get("state_file") or "").strip()
    return Path(raw).expanduser() if raw else data_dir() / "state.json"


def log_path_for(cfg: dict) -> Path:
    raw = str(cfg.get("log_file") or "").strip()
    return Path(raw).expanduser() if raw else data_dir() / "sync.log"


def _ensure_dir_0700(path: Path) -> None:
    """Create missing parent directories with mode 0700."""
    missing: list[Path] = []
    current = Path(path)
    while not current.exists() and current != current.parent:
        missing.append(current)
        current = current.parent
    for folder in reversed(missing):
        folder.mkdir(mode=0o700, exist_ok=True)
        try:
            os.chmod(folder, 0o700)
        except OSError:
            pass


def log_line(cfg: dict, message: str) -> None:
    try:
        path = log_path_for(cfg)
        _ensure_dir_0700(path.parent)
        if path.exists() and path.stat().st_size > 1_000_000:
            path.write_text("", "utf-8")
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S")
        if path.exists():
            with path.open("a", encoding="utf-8") as fh:
                fh.write(f"{stamp} {message}\n")
        else:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                os.fchmod(fd, 0o600)
                with os.fdopen(fd, "a", encoding="utf-8") as fh:
                    fh.write(f"{stamp} {message}\n")
            except Exception:
                try:
                    os.close(fd)
                except OSError:
                    pass
                raise
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except Exception:
        pass


def _parse_env_file(path: Path, name: str) -> str:
    try:
        for line in path.read_text("utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[len("export ") :].strip()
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


def _bounded_request_id(full: str, suffix: str = "") -> str:
    if len(full) <= 100:
        return full
    digest = hashlib.sha1(full.encode("utf-8")).hexdigest()[:24]
    out = f"hermes-kanban-{digest}{suffix}"
    return (
        out[:100]
        if len(out) <= 100
        else f"hermes-kanban-{hashlib.sha1(full.encode('utf-8')).hexdigest()[:40]}"[
            :100
        ]
    )


class _StopTick(Exception):
    """Internal clean stop for one reconcile tick (pacing, rate limit, budget)."""

    def __init__(self, kind: str = ""):
        super().__init__(kind)
        self.kind = kind


_RATE_LIMIT_MESSAGE_RE = re.compile(
    r"(?i)(at most \d+ write calls|too many requests|rate.?limit|try again later)"
)


def _retry_after_from_text(text: str, default: int = 60) -> int:
    for pattern in (r"(?i)retry after (\d+)", r"(?i)in (\d+) seconds?"):
        match = re.search(pattern, str(text or ""))
        if match:
            try:
                return max(1, int(match.group(1)))
            except Exception:
                pass
    return int(default)


def _parse_http_error_body(body_text: str) -> tuple[dict, str]:
    """Return (structured payload, message) from an HTTP error response body."""
    text = (body_text or "").strip()
    if not text:
        return {}, ""
    try:
        data = json.loads(text)
    except Exception:
        return {}, (body_text or "")[:500].strip()
    if isinstance(data, str):
        return {}, data.strip()
    if not isinstance(data, dict):
        return {}, ""
    payload = dict(data)
    message = ""
    err = data.get("error")
    if isinstance(err, dict):
        inner_message = err.get("message")
        code = err.get("code")
        payload["error"] = str(
            code if code is not None else (inner_message or "")
        ).strip()
        if isinstance(err.get("data"), dict):
            for key, value in err["data"].items():
                payload.setdefault(key, value)
        message = str(inner_message or data.get("message") or "").strip()
    elif isinstance(err, str):
        payload["error"] = err.strip()
        message = str(data.get("message") or "").strip()
    else:
        message = str(data.get("message") or "").strip()
    return payload, message


# --------------------------------------------------------------------------
# MCP client
# --------------------------------------------------------------------------
_AUTH_CODE_VALUES = {"401", "403", "unauthorized", "forbidden", "auth"}
_AUTH_MESSAGE_RE = re.compile(
    r"(?i)(\bunauthorized\b|\bunauthenticated\b|\bforbidden\b|"
    r"\btoken\s+(?:expired|invalid)\b|\binvalid\s+token\b|\bexpired\s+token\b|"
    r"\b(?:401|403)\b)"
)


def _is_auth_error(
    *, http_status: Any = None, code: Any = None, message: Any = ""
) -> bool:
    try:
        if int(http_status) in (401, 403):
            return True
    except (TypeError, ValueError):
        pass
    if code is not None:
        try:
            if int(code) in (401, 403):
                return True
        except (TypeError, ValueError):
            pass
        if str(code).strip().lower() in _AUTH_CODE_VALUES:
            return True
    return bool(_AUTH_MESSAGE_RE.search(str(message or "")))


class McpError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        code: Any = None,
        auth: bool = False,
        payload: Optional[dict] = None,
        budget: bool = False,
        retry_after: Optional[float] = None,
        rate_limited: bool = False,
        paced: bool = False,
    ):
        super().__init__(message)
        self.code = code
        self.auth = auth
        self.payload = payload or {}
        self.budget = budget
        self.retry_after = retry_after
        self.rate_limited = rate_limited
        self.paced = paced


class McpClient:
    """Minimal JSON-RPC 2.0 client for the OpenTodo MCP endpoint."""

    def __init__(
        self,
        url: str,
        token: str,
        *,
        timeout: float = 4.0,
        deadline: Optional[float] = None,
    ):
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
            "User-Agent": "hermes-opentodo-kanban-sync/0.4.1",
        }
        req = urllib.request.Request(
            self.url,
            data=json.dumps(body).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self._request_timeout()) as resp:
                raw = resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            body_text = ""
            try:
                body_text = exc.read().decode("utf-8", "replace")
            except Exception:
                body_text = ""
            err_payload, body_message = _parse_http_error_body(body_text)
            retry_after = None
            raw_retry = None
            try:
                headers_obj = getattr(exc, "headers", None) or getattr(
                    exc, "hdrs", None
                )
                if headers_obj is not None:
                    raw_retry = headers_obj.get("Retry-After")
            except Exception:
                raw_retry = None
            if raw_retry is not None and str(raw_retry).strip():
                try:
                    retry_after = max(1, int(float(str(raw_retry).strip())))
                except Exception:
                    retry_after = None
            message = body_message or f"HTTP {exc.code}"
            err_code = str(err_payload.get("error") or "").strip().lower()
            rate_limited = exc.code == 429 or err_code == "rate_limited"
            if rate_limited and retry_after is None:
                retry_after = _retry_after_from_text(message, 60)
            raise McpError(
                message,
                code=exc.code,
                auth=_is_auth_error(
                    http_status=exc.code,
                    code=err_payload.get("error"),
                    message=message,
                ),
                payload=err_payload,
                retry_after=retry_after,
                rate_limited=rate_limited,
            )
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise McpError(f"transport error: {exc}", code="transport")
        payload = _parse_rpc_body(raw)
        if isinstance(payload, dict) and payload.get("error"):
            err = payload["error"]
            raw_code = err.get("code") if isinstance(err, dict) else err
            if isinstance(err, dict):
                err_code = str(err.get("code") or "").strip().lower()
                message = "MCP error: " + str(
                    err.get("message") or err.get("code") or err
                )
                data = err.get("data") if isinstance(err.get("data"), dict) else {}
                merged = dict(payload)
                for key, value in data.items():
                    merged.setdefault(key, value)
                if err_code:
                    merged["error"] = err_code
                payload = merged
                raw_retry_after = data.get("retry_after")
            else:
                err_code = str(err or "").strip().lower()
                message = f"MCP error: {err}"
                raw_retry_after = None
            rate_limited = err_code == "rate_limited" or bool(
                _RATE_LIMIT_MESSAGE_RE.search(message)
            )
            retry_after = None
            if rate_limited:
                if raw_retry_after is not None:
                    try:
                        retry_after = max(1, int(float(raw_retry_after)))
                    except Exception:
                        retry_after = None
                if retry_after is None:
                    retry_after = _retry_after_from_text(message, 60)
            raise McpError(
                message,
                code="rpc",
                auth=_is_auth_error(code=raw_code, message=message),
                payload=payload,
                rate_limited=rate_limited,
                retry_after=retry_after,
            )
        return payload.get("result", {}) if isinstance(payload, dict) else {}

    def _ensure_initialized(self) -> None:
        if self._initialized:
            return
        self._rpc(
            "initialize",
            {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": PLUGIN_NAME, "version": "0.4.1"},
            },
        )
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
            message = (
                structured.get("message") or structured.get("error") or "tool error"
            )
            raise McpError(
                str(message),
                code=structured.get("error"),
                payload=structured,
                auth=_is_auth_error(code=structured.get("error"), message=message),
            )
        return structured

    def list_tools(self) -> list[dict]:
        self._ensure_initialized()
        result = self._rpc("tools/list", {})
        tools = result.get("tools") if isinstance(result, dict) else None
        if not isinstance(tools, list):
            return []
        return [tool for tool in tools if isinstance(tool, dict)]


# --------------------------------------------------------------------------
# error classification: pacing, rate limits, absent task, stale project
# --------------------------------------------------------------------------
# Only task-scoped evidence that the mapped OpenTodo task itself does not
# exist (deleted, trashed, or not visible to this token) may retire an entry.
TASK_ABSENT_ERROR_CODES = {"no_such_task", "task_not_found", "task_deleted"}
_NON_ABSENT_ERROR_CODES = {
    "rpc",
    "transport",
    "create",
    "conflict",
    "parse",
    "empty",
    "budget",
    "pacing",
}
_TASK_ABSENT_MESSAGE_RE = re.compile(
    r"(?i)(no such task\b|task not found\b|\btask\s+[\w\-]+\s+not found\b|unknown, deleted)"
)
_OTHER_NOT_FOUND_RE = re.compile(
    r"(?i)(?:\b(?:section|assignee|project|member|comment|workspace|label|column)\b"
    r"[^.;\n]{0,80}?\b(?:not found|does not exist|unknown|deleted|missing)\b|"
    r"\bno such\s+(?:section|assignee|project|member|comment|workspace)\b)"
)
_SCOPE_OBJECTS = ("section", "project", "member", "assignee", "comment", "workspace")
_TRANSIENT_MESSAGE_RE = re.compile(
    r"(?i)(rate.?limit|too many requests|timeout|timed out|\b429\b|\b50[0234]\b|"
    r"transport error|temporar|unavailable)"
)


def is_rate_limited_error(exc: Exception) -> bool:
    if not isinstance(exc, McpError):
        return False
    if getattr(exc, "rate_limited", False):
        return True
    code = exc.code
    if code == 429 or str(code or "").strip() == "429":
        return True
    payload = exc.payload if isinstance(exc.payload, dict) else {}
    if str(payload.get("error") or "").strip().lower() == "rate_limited":
        return True
    return bool(_RATE_LIMIT_MESSAGE_RE.search(str(exc)))


def retry_after_seconds(exc: Exception) -> int:
    raw = getattr(exc, "retry_after", None)
    if raw is not None:
        try:
            return max(1, int(float(raw)))
        except Exception:
            pass
    return _retry_after_from_text(str(exc), 60)


def is_absent_error(exc: Exception, ot_id: Optional[str] = None) -> bool:
    """True only with task-scoped evidence that ``exc`` means the task is gone."""
    if not isinstance(exc, McpError):
        return False
    if (
        exc.auth
        or exc.budget
        or getattr(exc, "paced", False)
        or getattr(exc, "rate_limited", False)
    ):
        return False
    if is_rate_limited_error(exc):
        return False
    code = exc.code
    if isinstance(code, int):
        if code == 429 or code >= 500:
            return False
    elif code == 429:
        return False
    payload = exc.payload if isinstance(exc.payload, dict) else {}
    pcode = str(payload.get("error") or "").strip().lower()
    ccode = str(code).strip().lower() if code is not None else ""
    if ccode == "rate_limited" or pcode == "rate_limited":
        return False
    if ccode in _NON_ABSENT_ERROR_CODES or pcode in _NON_ABSENT_ERROR_CODES:
        return False
    text = str(exc)
    if _TRANSIENT_MESSAGE_RE.search(text):
        return False
    if ccode in TASK_ABSENT_ERROR_CODES or pcode in TASK_ABSENT_ERROR_CODES:
        return True
    not_found = ccode == "not_found" or pcode == "not_found" or code in (404, 410)
    if not not_found:
        return False
    if _OTHER_NOT_FOUND_RE.search(text):
        return False
    ids = payload.get("ids")
    if isinstance(ids, list):
        ids_clean = [str(i) for i in ids if str(i).strip()]
        if ids_clean:
            if ot_id is not None:
                return len(ids_clean) == 1 and ids_clean[0] == str(ot_id)
            if len(ids_clean) == 1:
                return True
    return bool(_TASK_ABSENT_MESSAGE_RE.search(text))


def _is_cache_scope_error(exc: Exception) -> bool:
    """True for project/section/member/assignee/comment/workspace lookup misses."""
    if not isinstance(exc, McpError):
        return False
    if (
        exc.auth
        or exc.budget
        or getattr(exc, "paced", False)
        or getattr(exc, "rate_limited", False)
    ):
        return False
    if is_rate_limited_error(exc):
        return False
    if is_absent_error(exc, None):
        return False
    code = exc.code
    if code == 429 or (isinstance(code, int) and code >= 500):
        return False
    payload = exc.payload if isinstance(exc.payload, dict) else {}
    pcode = str(payload.get("error") or "").strip().lower()
    ccode = str(code).strip().lower() if code is not None else ""
    if ccode in (
        "rpc",
        "transport",
        "parse",
        "empty",
        "budget",
        "pacing",
        "rate_limited",
    ):
        return False
    if pcode in (
        "rpc",
        "transport",
        "parse",
        "empty",
        "budget",
        "pacing",
        "rate_limited",
    ):
        return False
    text = str(exc)
    if _TRANSIENT_MESSAGE_RE.search(text):
        return False
    if _OTHER_NOT_FOUND_RE.search(text):
        return True
    for candidate in (pcode, ccode):
        if (
            candidate
            and any(obj in candidate for obj in _SCOPE_OBJECTS)
            and ("not_found" in candidate or "missing" in candidate)
        ):
            return True
    return False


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
    return {
        "version": 1,
        "project": {},
        "tasks": {},
        "ot_tasks": {},
        "meta": {"warned": {}},
    }


class StateStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.lock_path = self.path.with_suffix(self.path.suffix + ".lock")
        self._fh = None

    def acquire(self, wait: float = 1.5) -> bool:
        try:
            _ensure_dir_0700(self.lock_path.parent)
            fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                os.fchmod(fd, 0o600)
                self._fh = os.fdopen(fd, "a+")
            except Exception:
                try:
                    os.close(fd)
                except OSError:
                    pass
                raise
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
        tasks = raw.get("tasks")
        if isinstance(tasks, dict):
            for entry in tasks.values():
                if isinstance(entry, dict) and entry.get("section") == "In Progress":
                    entry["section"] = "Running"
        return raw

    def load_locked(self, wait: float = 1.5) -> Optional[dict]:
        if not self.acquire(wait):
            return None
        try:
            return self.load()
        finally:
            self.release()

    def mutate(self, fn: Any, wait: float = 1.5) -> Any:
        if not self.acquire(wait):
            return None
        try:
            state = self.load()
            result = fn(state)
            self.save(state)
            return result
        finally:
            self.release()

    def save(self, state: dict) -> None:
        rendered = json.dumps(state, ensure_ascii=False, indent=1, sort_keys=True)
        try:
            if self.path.exists() and self.path.read_text("utf-8") == rendered:
                try:
                    os.chmod(self.path, 0o600)
                except OSError:
                    pass
                return
        except Exception:
            pass
        _ensure_dir_0700(self.path.parent)
        tmp = self.path.with_suffix(self.path.suffix + f".tmp.{os.getpid()}")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(rendered)
        except Exception:
            try:
                os.close(fd)
            except OSError:
                pass
            raise
        os.replace(tmp, self.path)
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass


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


def read_cards(
    db_path: Path,
    task_id: Optional[str] = None,
    *,
    include_archived: bool = False,
) -> list[dict]:
    conn = _open_ro(db_path)
    try:
        if task_id:
            rows = conn.execute(
                "SELECT id, title, body, status, assignee, priority, result, completed_at,"
                " created_at, current_run_id FROM tasks WHERE id = ?",
                (task_id,),
            ).fetchall()
        elif include_archived:
            rows = conn.execute(
                "SELECT id, title, body, status, assignee, priority, result, completed_at,"
                " created_at, current_run_id FROM tasks ORDER BY created_at ASC",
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
            if card.get("status") == "archived" and not include_archived:
                continue
            cards.append(card)
        return cards
    finally:
        conn.close()


def read_all_card_statuses(db_path: Path) -> dict[str, str]:
    """All Hermes card id -> status, including archived rows. Raises on DB failure."""
    conn = _open_ro(db_path)
    try:
        rows = conn.execute("SELECT id, status FROM tasks").fetchall()
        return {str(row["id"]): str(row["status"] or "") for row in rows}
    finally:
        conn.close()


def _merge_diff(latest: dict, current: dict, baseline: dict) -> bool:
    """Apply only fields changed between ``baseline`` and ``current`` onto ``latest``."""
    changed = False
    for key, cur_val in current.items():
        base_has = key in baseline
        base_val = baseline.get(key)
        if base_has and cur_val == base_val:
            continue
        if isinstance(cur_val, dict):
            if not base_has or not isinstance(base_val, dict):
                if key not in latest or latest.get(key) != cur_val:
                    latest[key] = copy.deepcopy(cur_val)
                    changed = True
            else:
                lat_val = latest.get(key)
                if not isinstance(lat_val, dict):
                    lat_val = {}
                    latest[key] = lat_val
                    changed = True
                if _merge_diff(lat_val, cur_val, base_val):
                    changed = True
        else:
            if not base_has or cur_val != base_val:
                if key not in latest or latest.get(key) != cur_val:
                    latest[key] = copy.deepcopy(cur_val)
                    changed = True
    for key in list(baseline.keys()):
        if key not in current and key in latest:
            del latest[key]
            changed = True
    return changed


def _cap_seen_markers(seen: list) -> list[str]:
    markers = [str(m) for m in seen]
    comment_idx = [i for i, m in enumerate(markers) if m.startswith("comment:")]
    other_idx = [i for i, m in enumerate(markers) if not m.startswith("comment:")]
    keep = set(comment_idx[-MAX_SEEN_COMMENT_MARKERS:]) | set(
        other_idx[-MAX_SEEN_MARKERS:]
    )
    return [m for i, m in enumerate(markers) if i in keep]


def read_comments(db_path: Path, task_id: str, after_id: int = 0) -> list[dict]:
    conn = _open_ro(db_path)
    try:
        rows = conn.execute(
            "SELECT id, author, body FROM task_comments WHERE task_id = ? AND id > ?"
            " ORDER BY id ASC",
            (task_id, int(after_id or 0)),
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


def _load_hermes_kanban_api() -> tuple[Any, Any]:
    """Import seam for the supported Hermes kanban API; (None, None) on failure."""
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
        return kb, kbc
    except Exception:
        return None, None


def build_description(card: dict, token: str = "") -> str:
    body = excerpt(card.get("body") or "", 800, token)
    tail = f"Hermes card {card['id']}"
    return f"{body}\n\n{tail}" if body else tail


HERMES_FOOTER_RE = re.compile(r"(?:\A|\n)[ \t]*Hermes card[ \t]+\S+[ \t]*\s*\Z")
HERMES_FOOTER_ANYWHERE_RE = re.compile(r"Hermes card\s+([^\s]+)")


def strip_hermes_footer(text: Any) -> str:
    raw = str(text or "")
    match = HERMES_FOOTER_RE.search(raw)
    if not match:
        return raw.rstrip()
    return raw[: match.start()].rstrip()


def has_hermes_footer(text: Any) -> bool:
    return bool(HERMES_FOOTER_ANYWHERE_RE.search(str(text or "")))


hermes_body = strip_hermes_footer


def _ot_norm_desc(raw: Any, token: str = "") -> str:
    return excerpt(strip_hermes_footer(str(raw or "")), 800, token)


def hermes_priority_to_ot(value: Any) -> int:
    # Hermes: int 0 is the default, higher is sooner. OpenTodo: 1 highest .. 4 default.
    try:
        num = int(value)
    except (TypeError, ValueError):
        return 4
    if num >= 3:
        return 1
    if num == 2:
        return 2
    if num == 1:
        return 3
    return 4


def ot_priority_to_hermes(value: Any) -> int:
    try:
        num = int(value)
    except (TypeError, ValueError):
        return 0
    return {1: 3, 2: 2, 3: 1, 4: 0}.get(num, 0)


def hermes_snapshot(card: dict, token: str = "") -> dict:
    try:
        priority = int(card.get("priority") or 0)
    except (TypeError, ValueError):
        priority = 0
    return {
        "title": excerpt(card.get("title") or "(untitled)", 500, token) or "(untitled)",
        "body": excerpt(card.get("body") or "", 800, token),
        "priority": priority,
        "assignee": canonical_assignee(card.get("assignee")),
    }


def ot_snapshot(card: dict, token: str = "", ot_assignee: Any = None) -> dict:
    return {
        "title": excerpt(card.get("title") or "(untitled)", 500, token) or "(untitled)",
        "description": build_description(card, token),
        "priority": hermes_priority_to_ot(card.get("priority")),
        "assignee": ot_assignee,
    }


# --------------------------------------------------------------------------
# sync engine
# --------------------------------------------------------------------------
class SyncEngine:
    def __init__(
        self,
        cfg: dict,
        *,
        client: Any = None,
        db_path: Optional[Path] = None,
        state_path: Optional[Path] = None,
        deadline: Optional[float] = None,
        token: Optional[str] = None,
        complete_card: Any = None,
    ):
        self.cfg = normalize_config(cfg)
        self.token = token if token is not None else read_token(self.cfg)
        self.db_path = Path(db_path) if db_path else None
        self.state_store = StateStore(
            Path(state_path) if state_path else state_path_for(self.cfg)
        )
        self.deadline = (
            deadline
            if deadline is not None
            else time.monotonic() + float(self.cfg.get("budget_seconds") or 8.0)
        )
        self.client = (
            client
            if client is not None
            else McpClient(
                str(self.cfg["mcp_url"]),
                self.token,
                timeout=float(self.cfg.get("request_timeout") or 4.0),
                deadline=self.deadline,
            )
        )
        # Reverse-sync completion hook: (board, task_id, result_text, metadata) -> (ok, reason).
        # Default goes through the supported Hermes kanban API; tests inject a stub.
        self.complete_card = (
            complete_card if complete_card is not None else self._complete_hermes_card
        )
        self.summary: dict = {
            "created": 0,
            "updated": 0,
            "moved": 0,
            "commented": 0,
            "completed": 0,
            "pending": 0,
            "skipped": 0,
            "errors": [],
            "gone": 0,
            "reverse_completed": 0,
            "reverse_pending": 0,
            "reverse_noop": 0,
            "paced": 0,
            "rate_limited": 0,
            "section_missing": 0,
            "ot_created": 0,
            "ot_updated": 0,
            "ot_commented": 0,
            "conflicts": 0,
            "reverse_reopened": 0,
            "ot_untick_ignored": 0,
            "section_noop": 0,
        }
        self._warned_logged: set = set()
        self._baseline: Optional[dict] = None
        self._changed_this_tick = False
        self._section_missing_seen: set = set()
        self._bootstrap_failed_keys: set = set()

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

    def _note_section_missing(self, ctx: dict) -> None:
        ctx["section_missing"] = True
        key = ctx.get("key")
        if key is not None:
            if key in self._section_missing_seen:
                return
            self._section_missing_seen.add(key)
        self.summary["section_missing"] = self.summary.get("section_missing", 0) + 1

    def _section_name(self, key: str) -> str:
        fallback = DEFAULTS_FALLBACK.get(f"section_{key}") or key
        return str(self.cfg.get(f"section_{key}") or "").strip() or str(fallback)

    def _ordered_section_names(self) -> list[str]:
        default_to_key = {
            str(DEFAULTS_FALLBACK[f"section_{k}"]): k for k in SECTION_KEYS
        }
        configured = [self._section_name(k) for k in SECTION_KEYS]
        out: list[str] = []
        seen: set[str] = set()

        def add(name: str) -> None:
            if name and name not in seen:
                seen.add(name)
                out.append(name)

        for entry in self.cfg.get("section_order") or DEFAULT_SECTION_ORDER:
            raw = str(entry or "").strip()
            if not raw:
                continue
            if raw in configured:
                add(raw)
            elif raw in default_to_key:
                add(self._section_name(default_to_key[raw]))
            else:
                add(raw)
        for name in configured:
            add(name)
        return out

    def _assignee_for(self, profile: Optional[str]) -> Optional[str]:
        if not profile:
            return None
        return self.cfg["assignee_map"].get(profile)

    def _save(self, state: dict) -> None:
        if self._baseline is None:
            self._baseline = _empty_state()
        if state == self._baseline:
            return
        baseline = self._baseline

        def apply(latest: dict) -> bool:
            _merge_diff(latest, state, baseline)
            return True

        result = self.state_store.mutate(apply)
        if result:
            self._baseline = copy.deepcopy(state)
            self._changed_this_tick = True

    def _cfg_float(self, key: str, default: float) -> float:
        value = self.cfg.get(key, default)
        if value is None:
            return float(default)
        try:
            return float(value)
        except (TypeError, ValueError):
            return float(default)

    # ---- pacing / rate limits ----------------------------------------------
    def _pacer_state(self, state: dict) -> dict:
        meta = state.setdefault("meta", {})
        pacer = meta.get("pacer")
        if not isinstance(pacer, dict):
            pacer = {}
            meta["pacer"] = pacer
        now = time.time()
        capacity = max(1, int(self._cfg_float("write_calls_per_minute", 30)))
        rate = capacity / 60.0
        tokens = pacer.get("tokens")
        updated = pacer.get("updated_at")
        if tokens is None or updated is None:
            tokens = float(capacity)
        else:
            try:
                tokens = float(tokens) + max(0.0, now - float(updated)) * rate
            except (TypeError, ValueError):
                tokens = float(capacity)
            tokens = min(float(capacity), tokens)
        pacer["tokens"] = tokens
        pacer["updated_at"] = now
        day = time.strftime("%Y-%m-%d", time.localtime(now))
        if pacer.get("day") != day:
            pacer["day"] = day
            pacer["day_items"] = 0
        else:
            try:
                pacer["day_items"] = int(pacer.get("day_items") or 0)
            except (TypeError, ValueError):
                pacer["day_items"] = 0
        return pacer

    def _reserve_write(self, state: dict, tool: str, items_count: int) -> None:
        daily = max(1, int(self._cfg_float("daily_item_limit", 1000)))
        count = max(1, int(items_count or 0))
        outcome: dict = {}

        def reserve(latest: dict) -> bool:
            pacer = self._pacer_state(latest)
            if float(pacer.get("tokens") or 0) < 1.0:
                outcome["message"] = f"pacing: no write token left for {tool}"
                return True
            if int(pacer.get("day_items") or 0) + count > daily:
                outcome["message"] = (
                    f"pacing: daily item limit {daily} reached before {tool}"
                )
                return True
            pacer["tokens"] = float(pacer.get("tokens") or 0) - 1.0
            pacer["day_items"] = int(pacer.get("day_items") or 0) + count
            return True

        ran = self.state_store.mutate(reserve)
        if ran is None:
            raise McpError(
                f"pacing: state lock busy before {tool}", code="pacing", paced=True
            )
        if outcome.get("message"):
            raise McpError(outcome["message"], code="pacing", paced=True)

    def _record_rate_limit(self, state: dict, retry_after: int) -> None:
        until = time.time() + float(retry_after)

        def record(latest: dict) -> bool:
            pacer = self._pacer_state(latest)
            pacer["cooldown_until"] = until
            return True

        self.state_store.mutate(record)
        self.summary["rate_limited"] = self.summary.get("rate_limited", 0) + 1
        self._log(f"rate_limited retry_after={int(retry_after)}")

    def _call_tool(self, state: dict, client: Any, name: str, arguments: dict) -> dict:
        try:
            return client.call_tool(name, arguments)
        except McpError as exc:
            if is_rate_limited_error(exc):
                self._record_rate_limit(state, retry_after_seconds(exc))
                raise _StopTick("rate_limited")
            raise

    def _write_call(
        self, state: dict, tool: str, arguments: dict, items_count: int
    ) -> dict:
        try:
            self._reserve_write(state, tool, items_count)
        except McpError as exc:
            if getattr(exc, "paced", False) or str(exc.code) == "pacing":
                self.summary["paced"] = self.summary.get("paced", 0) + 1
                raise _StopTick("paced")
            raise
        return self._call_tool(state, self.client, tool, arguments)

    def _with_cache_retry(
        self, state: dict, project: dict, ids_for: Any, op: Any
    ) -> dict:
        before = ids_for(project)
        try:
            return op(project)
        except McpError as exc:
            if not _is_cache_scope_error(exc):
                raise
            self._invalidate_project(state)
            try:
                fresh = self.resolve_project(state, self.client, force=True)
            except _StopTick:
                raise
            if isinstance(project, dict):
                project.clear()
                project.update(fresh)
            if ids_for(project) == before:
                raise
            return op(project)

    # ---- project / sections ------------------------------------------------
    def _migrate_v040_sections(self, state: dict) -> bool:
        meta = state.setdefault("meta", {})
        migrations = meta.setdefault("migrations", {})
        if migrations.get("v040_sections"):
            return False
        tasks = state.get("tasks")
        if isinstance(tasks, dict):
            for entry in tasks.values():
                if not isinstance(entry, dict):
                    continue
                section = entry.get("section")
                if section in _SECTION_RENAMES:
                    entry["section"] = _SECTION_RENAMES[section]
                if (
                    entry.get("status") == "archived"
                    or entry.get("last_status") == "archived"
                ):
                    entry["section"] = self._section_name("done")
        project = state.get("project")
        if isinstance(project, dict):
            project.pop("sections", None)
            project["resolved_at"] = 0
        migrations["v040_sections"] = True
        return True

    def _migrate_v041_sections(self, state: dict) -> bool:
        meta = state.setdefault("meta", {})
        migrations = meta.setdefault("migrations", {})
        if migrations.get("v041_sections"):
            return False
        running_name = self._section_name("running")
        tasks = state.get("tasks")
        if isinstance(tasks, dict):
            for entry in tasks.values():
                if not isinstance(entry, dict):
                    continue
                section = entry.get("section")
                if section == "In Progress" or (
                    section == "Running" and running_name != "Running"
                ):
                    entry["section"] = running_name
        project = state.get("project")
        if isinstance(project, dict):
            project.pop("sections", None)
            project["resolved_at"] = 0
        migrations["v041_sections"] = True
        return True

    def _invalidate_project(self, state: dict) -> None:
        project = state.get("project")
        if not isinstance(project, dict):
            project = {}
            state["project"] = project
        project.pop("sections", None)
        project["resolved_at"] = 0
        self._save(state)

    def _server_tools(self, state: dict, client: Any) -> dict:
        meta = state.setdefault("meta", {})
        cached = meta.get("server_tools")
        ttl = self._cfg_float("project_cache_ttl_seconds", 900)
        if isinstance(cached, dict):
            if cached.get("error"):
                # Failed lookups are cached briefly so a transient tools/list
                # failure does not retry create_project/create_sections for the
                # full 15-minute TTL, yet a second tick inside the TTL won't
                # call tools/list again.
                ttl = min(ttl, 120.0)
            try:
                age = time.time() - float(cached.get("at") or 0)
            except (TypeError, ValueError):
                age = ttl + 1
            if age < ttl:
                return cached
        lister = getattr(client, "list_tools", None)
        tools: Optional[list] = None
        if callable(lister):
            try:
                listed = lister()
                tools = listed if isinstance(listed, list) else None
            except McpError as exc:
                if exc.auth:
                    raise
                if exc.budget:
                    raise _StopTick("budget")
                if is_rate_limited_error(exc):
                    self._record_rate_limit(state, retry_after_seconds(exc))
                    raise _StopTick("rate_limited")
            except Exception:
                tools = None
        if tools is None:
            # Record a failed lookup as temporarily unavailable, with a short TTL
            # so it is not retried for the full project cache duration.
            info = {
                "create_project": False,
                "create_sections": False,
                "at": int(time.time()),
                "error": True,
            }
            meta["server_tools"] = info
            self._save(state)
            return info
        names = {
            str(tool.get("name") or "") for tool in tools if isinstance(tool, dict)
        }
        info = {
            "create_project": "create_project" in names,
            "create_sections": "create_sections" in names,
            "at": int(time.time()),
        }
        meta["server_tools"] = info
        self._save(state)
        return info

    @staticmethod
    def _find_project(projects: Any, wanted_id: str, name: str) -> Optional[dict]:
        for proj in projects or []:
            if not isinstance(proj, dict):
                continue
            pname = str(((proj.get("untrusted_text") or {}).get("name")) or "").strip()
            if wanted_id and proj.get("id") == wanted_id:
                return proj
            if not wanted_id and pname == name:
                return proj
        return None

    @staticmethod
    def _sections_map(match: dict) -> dict:
        sections: dict = {}
        for sec in match.get("sections") or []:
            if isinstance(sec, dict):
                sec_name = str(
                    ((sec.get("untrusted_text") or {}).get("name")) or ""
                ).strip()
                if sec_name and sec.get("id"):
                    sections[sec_name] = sec["id"]
        return sections

    def _creation_attempt_due(self, state: dict, key: str) -> bool:
        meta = state.setdefault("meta", {})
        backoff = max(0.0, self._cfg_float("retry_backoff_seconds", 15))
        now = time.time()
        try:
            last = float(meta.get(key) or 0)
        except (TypeError, ValueError):
            last = 0.0
        if now - last < backoff:
            return False
        meta[key] = int(now)
        self._save(state)
        return True

    def resolve_project(self, state: dict, client: Any, force: bool = False) -> dict:
        cached = state.get("project") or {}
        wanted_id = str(self.cfg.get("project_id") or "").strip()
        workspace = str(self.cfg.get("workspace") or "")
        name = str(self.cfg.get("project_name") or "Kanban")
        ttl = self._cfg_float("project_cache_ttl_seconds", 900)
        if not force and isinstance(cached, dict) and cached.get("id"):
            try:
                age = time.time() - float(cached.get("resolved_at") or 0)
            except (TypeError, ValueError):
                age = ttl + 1
            sections = cached.get("sections") or {}
            if (
                age < ttl
                and cached.get("workspace") == workspace
                and (not wanted_id or cached.get("id") == wanted_id)
                and cached.get("name", name) == name
                and all(
                    sec_name in sections for sec_name in self._ordered_section_names()
                )
            ):
                return cached
        res = self._call_tool(state, client, "list_projects", {"workspace": workspace})
        match = self._find_project(res.get("projects"), wanted_id, name)
        if not match and not wanted_id:
            tools = self._server_tools(state, client)
            if tools.get("create_project") and self._creation_attempt_due(
                state, "create_project_attempt_at"
            ):
                try:
                    self._write_call(
                        state,
                        "create_project",
                        {"workspace": workspace, "name": name},
                        1,
                    )
                except _StopTick:
                    raise
                except McpError as exc:
                    if exc.auth:
                        raise
                    self._warn_once(
                        state,
                        "create_project_failed",
                        f"create_project failed: {excerpt(str(exc), 200, self.token)}",
                    )
                else:
                    state.setdefault("meta", {}).pop("create_project_attempt_at", None)
                    res = self._call_tool(
                        state, client, "list_projects", {"workspace": workspace}
                    )
                    match = self._find_project(res.get("projects"), wanted_id, name)
        if not match:
            self._warn_once(
                state,
                "missing_project",
                f"OpenTodo project {wanted_id or (workspace + '/' + name)!r} not found"
                " — an owner account must create it in the OpenTodo workspace"
                " (agent tokens may lack create_project)",
            )
            self._save(state)
            raise _StopTick("project_missing")
        sections = self._sections_map(match)
        required = self._ordered_section_names()
        missing = [sec_name for sec_name in required if sec_name not in sections]
        if missing:
            tools = self._server_tools(state, client)
            if tools.get("create_sections") and self._creation_attempt_due(
                state, "create_sections_attempt_at"
            ):
                try:
                    self._write_call(
                        state,
                        "create_sections",
                        {
                            "project_id": match["id"],
                            "items": [
                                {"name": sec_name, "position": required.index(sec_name)}
                                for sec_name in missing
                            ],
                        },
                        len(missing),
                    )
                except _StopTick:
                    raise
                except McpError as exc:
                    if exc.auth:
                        raise
                    self._warn_once(
                        state,
                        "create_sections_failed",
                        f"create_sections failed: {excerpt(str(exc), 200, self.token)}",
                    )
                else:
                    state.setdefault("meta", {}).pop("create_sections_attempt_at", None)
                    res = self._call_tool(
                        state, client, "list_projects", {"workspace": workspace}
                    )
                    refreshed = None
                    for proj in res.get("projects") or []:
                        if isinstance(proj, dict) and proj.get("id") == match.get("id"):
                            refreshed = proj
                            break
                    if refreshed is not None:
                        match = refreshed
                        sections = self._sections_map(match)
            missing = [sec_name for sec_name in required if sec_name not in sections]
        if missing:
            self._warn_once(
                state,
                "missing_sections",
                f"OpenTodo project {match.get('id')} is missing sections: "
                f"{', '.join(missing)} — an owner account must create them in the"
                " project board (REST POST /api/v1/sections"
                " {name, project_id, position}); agent tokens cannot create sections",
            )
            self._save(state)
        ordered: dict = {}
        for sec_name in required:
            if sec_name in sections:
                ordered[sec_name] = sections[sec_name]
        for sec_name, sec_id in sections.items():
            if sec_name not in ordered:
                ordered[sec_name] = sec_id
        resolved = {
            "id": match.get("id"),
            "name": name,
            "workspace": workspace,
            "workspace_id": match.get("workspace_id"),
            "sections": ordered,
            "resolved_at": int(time.time()),
        }
        state["project"] = resolved
        self._save(state)
        return resolved

    # ---- adoption after state loss -----------------------------------------
    def _adopt_index(self, client: Any, project_id: str, state: dict) -> dict:
        """Hermes card id -> [(title, ot_id)] for uncompleted footer-tagged tasks."""
        used = {
            str(entry.get("ot_id"))
            for entry in state.get("tasks", {}).values()
            if entry.get("ot_id")
        }
        res = self._call_tool(
            state,
            client,
            "list_tasks",
            {"project_id": project_id, "include_completed": True, "limit": 200},
        )
        by_card: dict = {}
        footer_re = HERMES_FOOTER_ANYWHERE_RE
        for task in res.get("tasks") or []:
            if not isinstance(task, dict):
                continue
            if task.get("completed"):
                continue
            tid = task.get("id")
            if not tid or str(tid) in used:
                continue
            text = (
                task.get("untrusted_text")
                if isinstance(task.get("untrusted_text"), dict)
                else {}
            )
            title = str(text.get("title") or "").strip()
            desc = str(text.get("description") or task.get("description") or "")
            matches = footer_re.findall(desc)
            if not title or not matches:
                continue
            card_id = matches[-1].strip()
            if card_id:
                by_card.setdefault(card_id, []).append((title, str(tid)))
        return by_card

    @staticmethod
    def _adopt_match(adopt_index: dict, task_id: str, title: str) -> Optional[str]:
        candidates = adopt_index.get(str(task_id)) or []
        if len(candidates) != 1:
            return None
        cand_title, ot_id = candidates[0]
        if str(cand_title).strip() != str(title).strip():
            return None
        return ot_id

    # ---- Hermes card reopen detection --------------------------------------
    @staticmethod
    def _is_reopen(entry: Optional[dict], card: dict) -> bool:
        if not isinstance(entry, dict):
            return False
        status = str(card.get("status") or "").strip()
        if status in ("done", "archived"):
            return False
        if (
            entry.get("last_status") == "done"
            or entry.get("completed")
            or entry.get("rev_done")
        ):
            return True
        return "status:done" in {str(m) for m in (entry.get("seen") or [])}

    def _reopen_entry(self, entry: dict, card: dict) -> None:
        entry.pop("completed", None)
        entry["seen"] = [
            str(m) for m in (entry.get("seen") or []) if str(m) != "status:done"
        ]
        for flag in ("rev_done", "rev_done_reason", "rev_result"):
            entry.pop(flag, None)
        entry.pop("reopen_source", None)
        entry["reopen_gen"] = int(entry.get("reopen_gen") or 0) + 1
        if entry.get("ot_id"):
            entry["reopen_ot_id"] = str(entry["ot_id"])
        entry["last_status"] = None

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
        if (
            isinstance(entry.get("hsnap"), dict)
            and hermes_snapshot(card, self.token) != entry["hsnap"]
        ):
            return True
        try:
            if read_comments(
                self.db_path, card["id"], int(entry.get("last_comment_id") or 0)
            ):
                return True
        except Exception:
            pass
        return False

    def _card_needs_sync(
        self, entry: Optional[dict], card: dict, section_key: str
    ) -> bool:
        if entry is None or not entry.get("ot_id"):
            return True
        if self._is_reopen(entry, card):
            return True
        if entry.get("gone"):
            # Mirrored OpenTodo task was deleted/trashed: stop retrying it and
            # only rebuild the mirror if the Hermes card itself changed.
            return self._card_changed_since_gone(entry, card)
        if entry.get("pending"):
            return True
        if entry.get("last_status") != card.get("status"):
            return True
        if entry.get("section") != self._section_name(section_key):
            return True
        if (
            card.get("status") == "done"
            and self.cfg.get("complete_on_done")
            and not entry.get("completed")
        ):
            return True
        if card.get("status") == "blocked":
            reason = block_reason(self.db_path, card) or "no reason recorded"
            digest = hashlib.sha1(reason.encode("utf-8", "replace")).hexdigest()[:12]
            if f"blocked:{digest}" not in set(entry.get("seen") or []):
                return True
        try:
            comments = read_comments(
                self.db_path, card["id"], int(entry.get("last_comment_id") or 0)
            )
            if comments:
                return True
        except Exception:
            pass
        if (
            entry.get("ot_id")
            and not entry.get("completed")
            and not entry.get("gone")
            and isinstance(entry.get("hsnap"), dict)
            and hermes_snapshot(card, self.token) != entry["hsnap"]
        ):
            return True
        return False

    def sync_card(
        self, state: dict, project: dict, adopt_index: dict, card: dict, board: str
    ) -> None:
        self._sync_cards(state, project, adopt_index, [card], board)

    def _mark_batch_pending(
        self, state: dict, chunk: list[dict], exc: Exception
    ) -> None:
        for ctx in chunk:
            self._mark_pending(state, ctx["entry"], exc)
            ctx["failed"] = True

    def _finalize_card(self, state: dict, ctx: dict, save: bool = True) -> None:
        entry = ctx["entry"]
        token = self.token
        entry["last_status"] = ctx["status"]
        entry["status"] = ctx["status"]
        entry["section"] = ctx.get("section_target")
        entry["assignee"] = ctx["ot_assignee"]
        entry["pending"] = False
        entry.pop("last_error", None)
        entry.pop("attempts", None)
        entry.pop("next_retry_at", None)
        entry["synced_at"] = int(time.time())
        entry["snap"] = ot_snapshot(ctx["card"], token, ctx.get("ot_assignee"))
        entry["hsnap"] = hermes_snapshot(ctx["card"], token)
        if save:
            self._save(state)

    @staticmethod
    def _item_result(results: Any, index: int, expected_id: Any) -> Optional[dict]:
        if not isinstance(results, list):
            return None
        if index < len(results):
            item = results[index]
            if isinstance(item, dict):
                rid = item.get("id")
                if expected_id is None or rid is None or str(rid) == str(expected_id):
                    return item
        for item in results:
            if isinstance(item, dict) and str(item.get("id")) == str(expected_id):
                return item
        return None

    @staticmethod
    def _item_ok(result: Any, expected_id: Any) -> bool:
        if not isinstance(result, dict):
            return False
        if result.get("error"):
            return False
        if str(result.get("status") or "").lower() in ("error", "failed"):
            return False
        rid = result.get("id")
        if rid is not None and expected_id is not None and str(rid) != str(expected_id):
            return False
        return True

    def _sync_cards(
        self,
        state: dict,
        project: dict,
        adopt_index: dict,
        cards: list[dict],
        board: str,
    ) -> None:
        token = self.token
        active: list[dict] = []
        for card in cards:
            task_id = str(card["id"])
            key = f"{board}:{task_id}"
            entry = state.setdefault("tasks", {}).get(key)
            if entry is None:
                entry = {
                    "ot_id": None,
                    "status": None,
                    "section": None,
                    "seen": [],
                    "last_comment_id": 0,
                    "pending": False,
                }
                state["tasks"][key] = entry
            status = str(card.get("status") or "").strip()
            if status == "archived":
                self.summary["skipped"] += 1
                continue
            section_key = STATUS_TO_SECTION_KEY.get(status, "todo")
            section_name = self._section_name(section_key)
            profile = canonical_assignee(card.get("assignee"))
            ot_assignee = self._assignee_for(profile)
            title = (
                excerpt(card.get("title") or "(untitled)", 500, token) or "(untitled)"
            )

            was_reopen = self._is_reopen(entry, card)
            if was_reopen:
                self._reopen_entry(entry, card)
                self._save(state)

            # A mapped OpenTodo task that was deleted/trashed stays gone: the card
            # is skipped while unchanged. When the Hermes card itself changed,
            # drop the dead mapping and rebuild the mirror as a brand-new task.
            if entry.get("gone"):
                if not self._card_changed_since_gone(entry, card):
                    self.summary["skipped"] += 1
                    continue
                entry["ot_id"] = None
                entry["section"] = None
                entry["last_status"] = None
                entry["seen"] = []
                entry["last_comment_id"] = 0
                entry["recreated"] = int(entry.get("recreated") or 0) + 1
                for flag in (
                    "completed",
                    "gone",
                    "gone_at",
                    "gone_status",
                    "gone_title",
                    "reopen_ot_id",
                ):
                    entry.pop(flag, None)
                self._save(state)

            active.append(
                {
                    "card": card,
                    "task_id": task_id,
                    "key": key,
                    "entry": entry,
                    "status": status,
                    "section_key": section_key,
                    "section_name": section_name,
                    "section_target": section_name
                    if (project.get("sections") or {}).get(section_name)
                    else None,
                    "profile": profile,
                    "ot_assignee": ot_assignee,
                    "title": title,
                    "failed": False,
                }
            )
        if not active:
            return

        need_create: list[dict] = []
        for ctx in active:
            entry = ctx["entry"]
            if entry.get("ot_id"):
                continue
            adopted = self._adopt_match(adopt_index, ctx["task_id"], ctx["title"])
            if adopted:
                entry["ot_id"] = adopted
                entry["adopted"] = True
                self._save(state)
                continue
            need_create.append(ctx)
        if need_create:
            self._create_cards(state, project, need_create, board)
        self._move_cards(state, project, active)
        self._update_cards(state, active)
        need_complete = self._comment_cards(state, project, active, board)
        if need_complete:
            self._complete_cards(state, project, need_complete)

    def _create_request_id(self, board: str, chunk: list[dict], use_batch: bool) -> str:
        if use_batch:

            def batch_key(c: dict) -> str:
                key = c["key"]
                if c["entry"].get("recreated"):
                    key += f"-r{int(c['entry']['recreated'])}"
                return key

            keys = "\n".join(sorted(batch_key(c) for c in chunk))
            digest = hashlib.sha1(keys.encode("utf-8")).hexdigest()[:24]
            full = f"hermes-kanban-{board}-batch-{digest}"
            return _bounded_request_id(full)
        ctx = chunk[0]
        suffix = ""
        if ctx["entry"].get("recreated"):
            suffix = f"-r{int(ctx['entry']['recreated'])}"
        full = f"hermes-kanban-{board}-{ctx['task_id']}{suffix}"
        return _bounded_request_id(full, suffix)

    def _create_cards(
        self, state: dict, project: dict, need_create: list[dict], board: str
    ) -> None:
        token = self.token
        max_items = max(1, int(self._cfg_float("max_items_per_call", 50)))
        use_batch = len(need_create) >= 2
        for start in range(0, len(need_create), max_items):
            chunk = need_create[start : start + max_items]
            request_id = self._create_request_id(board, chunk, use_batch)

            def build_items(proj: dict, chunk: list[dict] = chunk) -> list[dict]:
                items: list[dict] = []
                for c in chunk:
                    item = {
                        "project_id": proj["id"],
                        "title": c["title"],
                        "description": build_description(c["card"], token),
                        "priority": hermes_priority_to_ot(c["card"].get("priority")),
                    }
                    if c.get("section_target"):
                        section_id = (proj.get("sections") or {}).get(
                            c["section_target"]
                        )
                        if section_id:
                            item["section_id"] = section_id
                    if c["ot_assignee"]:
                        item["assignee"] = c["ot_assignee"]
                    items.append(item)
                return items

            def ids_for(proj: dict, chunk: list[dict] = chunk) -> tuple:
                return tuple(
                    (
                        c["key"],
                        proj.get("id"),
                        (proj.get("sections") or {}).get(c["section_target"])
                        if c.get("section_target")
                        else None,
                    )
                    for c in chunk
                )

            def op(
                proj: dict,
                chunk: list[dict] = chunk,
                request_id: str = request_id,
            ) -> dict:
                items = build_items(proj, chunk)
                return self._write_call(
                    state,
                    "create_tasks",
                    {"client_request_id": request_id, "items": items},
                    len(items),
                )

            try:
                res = self._with_cache_retry(state, project, ids_for, op)
            except _StopTick:
                raise
            except McpError as exc:
                if exc.auth:
                    raise
                if exc.budget and not getattr(exc, "paced", False):
                    self._mark_batch_pending(state, chunk, exc)
                    raise _StopTick("budget")
                self._mark_batch_pending(state, chunk, exc)
                continue
            except Exception as exc:  # noqa: BLE001 - never escape
                self._mark_batch_pending(state, chunk, exc)
                continue

            results = res.get("results") if isinstance(res, dict) else None
            if not isinstance(results, list):
                results = []
            for i, c in enumerate(chunk):
                result = results[i] if i < len(results) else None
                rid = result.get("id") if isinstance(result, dict) else None
                status_val = (
                    str(result.get("status") or "").lower()
                    if isinstance(result, dict)
                    else ""
                )
                ok = (
                    isinstance(result, dict)
                    and bool(rid)
                    and not result.get("error")
                    and status_val not in ("error", "failed")
                )
                if ok:
                    entry = c["entry"]
                    entry["ot_id"] = str(rid)
                    entry["section"] = c.get("section_target")
                    entry["title"] = c["title"]
                    entry["assignee"] = c["ot_assignee"]
                    entry["snap"] = ot_snapshot(c["card"], token, c["ot_assignee"])
                    entry["hsnap"] = hermes_snapshot(c["card"], token)
                    if c.get("section_target") is None:
                        self._note_section_missing(c)
                    self.summary["created"] += 1
                else:
                    detail = ""
                    if isinstance(result, dict):
                        detail = result.get("error") or result.get("message") or ""
                    err = McpError(
                        f"create_tasks item failed: {detail or 'missing id'}",
                        code="create",
                    )
                    self._mark_pending(state, c["entry"], err)
                    c["failed"] = True
            self._save(state)

    def _move_cards(self, state: dict, project: dict, active: list[dict]) -> None:
        groups: dict[str, list[dict]] = {}
        order: list[str] = []
        for ctx in active:
            if ctx["failed"]:
                continue
            entry = ctx["entry"]
            if not entry.get("ot_id"):
                continue
            if ctx.get("section_target") is None:
                entry["section"] = None
                self._note_section_missing(ctx)
                continue
            if entry.get("section") == ctx["section_name"]:
                continue
            name = ctx["section_name"]
            if name not in groups:
                groups[name] = []
                order.append(name)
            groups[name].append(ctx)
        if not order:
            return
        max_items = max(1, int(self._cfg_float("max_items_per_call", 50)))
        for section_name in order:
            group = [c for c in groups[section_name] if not c["failed"]]
            for start in range(0, len(group), max_items):
                chunk = group[start : start + max_items]
                if not chunk:
                    continue

                def ids_for(proj: dict, section_name: str = section_name) -> tuple:
                    return (
                        proj.get("id"),
                        (proj.get("sections") or {}).get(section_name),
                    )

                def op(
                    proj: dict,
                    chunk: list[dict] = chunk,
                    section_name: str = section_name,
                ) -> Optional[dict]:
                    section_id = (proj.get("sections") or {}).get(section_name)
                    if not section_id:
                        return None
                    ids = [str(c["entry"]["ot_id"]) for c in chunk]
                    return self._write_call(
                        state,
                        "move_tasks",
                        {
                            "ids": ids,
                            "project_id": proj["id"],
                            "section_id": section_id,
                        },
                        len(ids),
                    )

                try:
                    res = self._with_cache_retry(state, project, ids_for, op)
                except _StopTick:
                    raise
                except McpError as exc:
                    if exc.auth:
                        raise
                    if exc.budget and not getattr(exc, "paced", False):
                        self._mark_batch_pending(state, chunk, exc)
                        raise _StopTick("budget")
                    for c in chunk:
                        ot_id = c["entry"].get("ot_id")
                        if ot_id and is_absent_error(exc, ot_id):
                            self._mark_gone(state, c["entry"], c["card"], exc)
                        else:
                            self._mark_pending(state, c["entry"], exc)
                        c["failed"] = True
                    continue
                except Exception as exc:  # noqa: BLE001 - never escape
                    self._mark_batch_pending(state, chunk, exc)
                    continue

                if res is None:
                    for c in chunk:
                        c["entry"]["section"] = None
                        self._note_section_missing(c)
                    self._save(state)
                    continue

                results = res.get("results") if isinstance(res, dict) else None
                for i, c in enumerate(chunk):
                    expected = c["entry"].get("ot_id")
                    result = self._item_result(results, i, expected)
                    if self._item_ok(result, expected):
                        c["entry"]["section"] = section_name
                        self.summary["moved"] += 1
                    else:
                        detail = ""
                        if isinstance(result, dict):
                            detail = result.get("error") or result.get("message") or ""
                        err = McpError(
                            f"move_tasks item failed: {detail or 'no result'}",
                            code="move",
                        )
                        self._mark_pending(state, c["entry"], err)
                        c["failed"] = True
                self._save(state)

    def _update_cards(self, state: dict, active: list[dict]) -> None:
        token = self.token
        queue: list[dict] = []
        for ctx in active:
            if ctx["failed"]:
                continue
            entry = ctx["entry"]
            if not entry.get("ot_id") or entry.get("gone") or entry.get("completed"):
                continue
            snap = entry.get("hsnap")
            if not isinstance(snap, dict):
                continue
            cur = hermes_snapshot(ctx["card"], token)
            if cur == snap:
                continue
            item: dict = {"id": str(entry["ot_id"])}
            if snap.get("title") != cur["title"]:
                item["title"] = cur["title"]
            if snap.get("body") != cur["body"]:
                item["description"] = build_description(ctx["card"], token)
            if snap.get("priority") != cur["priority"]:
                item["priority"] = hermes_priority_to_ot(ctx["card"].get("priority"))
            if snap.get("assignee") != cur["assignee"]:
                # Q4: null clears the OpenTodo assignee (profile unmapped or cleared).
                item["assignee"] = ctx.get("ot_assignee")
            if len(item) > 1:
                queue.append({"ctx": ctx, "item": item, "cur": cur})
        if not queue:
            return
        max_items = max(1, int(self._cfg_float("max_items_per_call", 50)))
        for start in range(0, len(queue), max_items):
            chunk = queue[start : start + max_items]
            if self._budget_left() <= 0.3:
                raise _StopTick("budget")
            items = [c["item"] for c in chunk]
            try:
                res = self._write_call(
                    state, "update_tasks", {"items": items}, len(items)
                )
            except _StopTick:
                raise
            except McpError as exc:
                if exc.auth:
                    raise
                if exc.budget and not getattr(exc, "paced", False):
                    self._mark_batch_pending(state, [c["ctx"] for c in chunk], exc)
                    raise _StopTick("budget")
                for c in chunk:
                    ctx = c["ctx"]
                    entry = ctx["entry"]
                    ot_id = entry.get("ot_id")
                    if ot_id and is_absent_error(exc, str(ot_id)):
                        self._mark_gone(state, entry, ctx["card"], exc)
                    else:
                        self._mark_pending(state, entry, exc)
                    ctx["failed"] = True
                continue
            except Exception as exc:  # noqa: BLE001 - never escape
                self._mark_batch_pending(state, [c["ctx"] for c in chunk], exc)
                continue
            results = res.get("results") if isinstance(res, dict) else None
            for i, c in enumerate(chunk):
                ctx = c["ctx"]
                entry = ctx["entry"]
                expected = entry.get("ot_id")
                result = self._item_result(results, i, expected)
                if self._item_ok(result, expected):
                    entry["snap"] = ot_snapshot(
                        ctx["card"], token, ctx.get("ot_assignee")
                    )
                    entry["hsnap"] = c["cur"]
                    entry["title"] = c["cur"]["title"]
                    entry["assignee"] = ctx.get("ot_assignee")
                    self.summary["updated"] += 1
                else:
                    detail = ""
                    if isinstance(result, dict):
                        detail = result.get("error") or result.get("message") or ""
                    err = McpError(
                        f"update_tasks item failed: {detail or 'no result'}",
                        code="update",
                    )
                    self._mark_pending(state, entry, err)
                    ctx["failed"] = True
            self._save(state)

    def _comment_cards(
        self,
        state: dict,
        project: dict,
        active: list[dict],
        board: str,
    ) -> list[dict]:
        need_complete: list[dict] = []
        token = self.token
        for ctx in active:
            if ctx["failed"]:
                continue
            entry = ctx["entry"]
            ot_id = entry.get("ot_id")
            if not ot_id:
                continue
            card = ctx["card"]
            task_id = ctx["task_id"]
            status = ctx["status"]
            profile = ctx["profile"]
            try:
                posts: list[tuple[str, str]] = []
                last_comment_id = int(entry.get("last_comment_id") or 0)
                for comment in read_comments(self.db_path, task_id, last_comment_id):
                    author = str(comment.get("author") or "worker")
                    raw_body = str(comment.get("body") or "")
                    if (
                        author.strip().casefold() == "opentodo"
                        or raw_body.lstrip().startswith("[OpenTodo]")
                    ):
                        # OpenTodo-side comment: never echo it back; still advance.
                        try:
                            entry["last_comment_id"] = max(
                                last_comment_id, int(comment["id"])
                            )
                            last_comment_id = int(entry["last_comment_id"])
                        except Exception:
                            pass
                        continue
                    text = excerpt(raw_body, 1500, token)
                    posts.append((f"comment:{comment['id']}", f"**{author}**: {text}"))
                prev_status = entry.get("last_status")
                if status == "running" and prev_status != "running":
                    posts.append(("status:running", f"Working: {profile or 'agent'}"))
                if status == "blocked":
                    reason = block_reason(self.db_path, card) or "no reason recorded"
                    digest = hashlib.sha1(
                        reason.encode("utf-8", "replace")
                    ).hexdigest()[:12]
                    posts.append(
                        (f"blocked:{digest}", f"Blocked: {excerpt(reason, 600, token)}")
                    )
                if status == "review" and prev_status != "review":
                    posts.append(("status:review", "Review: ready for review"))
                if status == "done" and prev_status != "done":
                    detail = excerpt(completion_summary(self.db_path, card), 600, token)
                    posts.append(
                        (
                            "status:done",
                            f"Completed: {detail}" if detail else "Completed",
                        )
                    )
                if not ctx["ot_assignee"]:
                    who = profile or "unassigned"
                    posts.append(
                        (
                            f"unmapped:{who}",
                            f"Profile: {who} (no OpenTodo agent account; task left unassigned)",
                        )
                    )

                seen = [str(m) for m in (entry.get("seen") or [])]
                seen_set = set(seen)
                reopen_gen = int(entry.get("reopen_gen") or 0)
                for marker, body in posts:
                    if marker in seen_set:
                        continue
                    id_parts = [board, task_id, marker]
                    if marker == "status:done" and reopen_gen > 0:
                        id_parts.append(str(reopen_gen))
                    comment_id = deterministic_uuid(*id_parts)
                    res = None
                    comment_ok = False
                    try:
                        res = self._write_call(
                            state,
                            "add_comment",
                            {"task_id": ot_id, "body": body[:10000], "id": comment_id},
                            1,
                        )
                        comment_ok = True
                    except _StopTick:
                        raise
                    except McpError as exc:
                        if (
                            isinstance(exc.payload, dict)
                            and exc.payload.get("error") == "conflict"
                        ):
                            comment_ok = True
                        else:
                            if exc.auth:
                                raise
                            if is_absent_error(exc, ot_id):
                                self._mark_gone(state, entry, card, exc)
                                ctx["failed"] = True
                                break
                            self._mark_pending(state, entry, exc)
                            ctx["failed"] = True
                            if exc.budget and not getattr(exc, "paced", False):
                                raise _StopTick("budget")
                            break
                    if comment_ok:
                        ot_comment_id = comment_id
                        if isinstance(res, dict):
                            results = res.get("results")
                            if (
                                isinstance(results, list)
                                and results
                                and isinstance(results[0], dict)
                                and results[0].get("id")
                            ):
                                ot_comment_id = str(results[0]["id"])
                        mirrored = entry.get("mirrored_ot_comment_ids")
                        mirrored = (
                            [str(m) for m in mirrored]
                            if isinstance(mirrored, list)
                            else []
                        )
                        if ot_comment_id and ot_comment_id not in mirrored:
                            mirrored.append(ot_comment_id)
                        entry["mirrored_ot_comment_ids"] = mirrored[-80:]
                    seen.append(marker)
                    seen_set.add(marker)
                    entry["seen"] = seen
                    if marker.startswith("comment:"):
                        try:
                            entry["last_comment_id"] = max(
                                last_comment_id, int(marker.split(":", 1)[1])
                            )
                            last_comment_id = int(entry["last_comment_id"])
                        except Exception:
                            pass
                    self.summary["commented"] += 1
                    self._save(state)
                if ctx["failed"]:
                    continue
                entry["seen"] = _cap_seen_markers(seen)
                self._save(state)
            except _StopTick:
                raise
            except McpError:
                raise
            except Exception as exc:  # noqa: BLE001 - never escape
                self._mark_pending(state, entry, exc)
                ctx["failed"] = True
                continue
            if (
                status == "done"
                and self.cfg.get("complete_on_done")
                and not entry.get("completed")
            ):
                need_complete.append(ctx)
            else:
                self._finalize_card(state, ctx)
        return need_complete

    def _complete_cards(
        self, state: dict, project: dict, need_complete: list[dict]
    ) -> None:
        max_items = max(1, int(self._cfg_float("max_items_per_call", 50)))
        for start in range(0, len(need_complete), max_items):
            chunk = [
                c for c in need_complete[start : start + max_items] if not c["failed"]
            ]
            if not chunk:
                continue

            def op(chunk: list[dict] = chunk) -> dict:
                ids = [str(c["entry"]["ot_id"]) for c in chunk]
                return self._write_call(state, "complete_tasks", {"ids": ids}, len(ids))

            try:
                res = op()
            except _StopTick:
                raise
            except McpError as exc:
                if exc.auth:
                    raise
                if exc.budget and not getattr(exc, "paced", False):
                    self._mark_batch_pending(state, chunk, exc)
                    raise _StopTick("budget")
                for c in chunk:
                    ot_id = c["entry"].get("ot_id")
                    if ot_id and is_absent_error(exc, ot_id):
                        self._mark_gone(state, c["entry"], c["card"], exc)
                    else:
                        self._mark_pending(state, c["entry"], exc)
                    c["failed"] = True
                continue
            except Exception as exc:  # noqa: BLE001 - never escape
                self._mark_batch_pending(state, chunk, exc)
                continue

            results = res.get("results") if isinstance(res, dict) else None
            for i, c in enumerate(chunk):
                expected = c["entry"].get("ot_id")
                result = self._item_result(results, i, expected)
                if self._item_ok(result, expected):
                    c["entry"]["completed"] = True
                    self.summary["completed"] += 1
                    self._finalize_card(state, c)
                else:
                    detail = ""
                    if isinstance(result, dict):
                        detail = result.get("error") or result.get("message") or ""
                    err = McpError(
                        f"complete_tasks item failed: {detail or 'no result'}",
                        code="complete",
                    )
                    self._mark_pending(state, c["entry"], err)
                    c["failed"] = True
            self._save(state)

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
        entry.pop("attempts", None)
        entry.pop("next_retry_at", None)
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
        entry["last_error"] = excerpt(str(exc), 200, self.token)
        attempts = int(entry.get("attempts") or 0) + 1
        entry["attempts"] = attempts
        base = max(0.0, self._cfg_float("retry_backoff_seconds", 15))
        cap = max(0.0, self._cfg_float("retry_backoff_max_seconds", 900))
        delay = min(cap, base * (2 ** (attempts - 1)))
        entry["next_retry_at"] = time.time() + max(0.0, delay)
        self.summary["pending"] += 1
        if len(self.summary["errors"]) < 5:
            self.summary["errors"].append(excerpt(str(exc), 160, self.token))
        self._save(state)

    # ---- first-run bootstrap/backfill --------------------------------------
    @staticmethod
    def _bootstrap_done(state: dict) -> bool:
        return bool(((state.get("meta") or {}).get("bootstrap") or {}).get("done"))

    def _bootstrap_ctx(
        self, card: dict, entry: dict, board: str, project: dict
    ) -> dict:
        token = self.token
        task_id = str(card["id"])
        status = str(card.get("status") or "").strip()
        section_key = STATUS_TO_SECTION_KEY.get(status, "todo")
        section_name = self._section_name(section_key)
        profile = canonical_assignee(card.get("assignee"))
        return {
            "card": card,
            "task_id": task_id,
            "key": f"{board}:{task_id}",
            "entry": entry,
            "status": status,
            "section_key": section_key,
            "section_name": section_name,
            "section_target": section_name
            if (project.get("sections") or {}).get(section_name)
            else None,
            "profile": profile,
            "ot_assignee": self._assignee_for(profile),
            "title": excerpt(card.get("title") or "(untitled)", 500, token)
            or "(untitled)",
            "failed": False,
        }

    def _bootstrap_complete(
        self, state: dict, board: str, candidates: list[dict]
    ) -> bool:
        if not candidates:
            return True
        max_items = max(1, int(self._cfg_float("max_items_per_call", 50)))
        token = self.token
        for start in range(0, len(candidates), max_items):
            chunk = [
                c
                for c in candidates[start : start + max_items]
                if not c["failed"]
                and c["entry"].get("ot_id")
                and not c["entry"].get("gone")
            ]
            if not chunk:
                continue
            if self._budget_left() <= 0.5:
                raise _StopTick("budget")
            ids = [str(c["entry"]["ot_id"]) for c in chunk]
            try:
                res = self._write_call(state, "complete_tasks", {"ids": ids}, len(ids))
            except _StopTick:
                raise
            except McpError as exc:
                if exc.auth:
                    raise
                if exc.budget and not getattr(exc, "paced", False):
                    self._mark_batch_pending(state, chunk, exc)
                    raise _StopTick("budget")
                failed_other = False
                for c in chunk:
                    ot_id = c["entry"].get("ot_id")
                    if ot_id and is_absent_error(exc, ot_id):
                        self._mark_gone(state, c["entry"], c["card"], exc)
                    else:
                        self._mark_pending(state, c["entry"], exc)
                        failed_other = True
                    c["failed"] = True
                    self._bootstrap_failed_keys.add(c["key"])
                if failed_other:
                    self._log(
                        f"board={board} bootstrap complete_tasks failed: "
                        f"{excerpt(str(exc), 200, token)}"
                    )
                    return False
                continue
            except Exception as exc:  # noqa: BLE001
                self._mark_batch_pending(state, chunk, exc)
                for c in chunk:
                    self._bootstrap_failed_keys.add(c["key"])
                self._log(
                    f"board={board} bootstrap complete_tasks failed: "
                    f"{excerpt(f'{type(exc).__name__}: {exc}', 200, token)}"
                )
                return False
            results = res.get("results") if isinstance(res, dict) else None
            for i, c in enumerate(chunk):
                expected = c["entry"].get("ot_id")
                result = self._item_result(results, i, expected)
                if self._item_ok(result, expected):
                    c["entry"]["completed"] = True
                    self.summary["completed"] += 1
                    self._finalize_card(state, c, save=False)
                else:
                    detail = ""
                    if isinstance(result, dict):
                        detail = result.get("error") or result.get("message") or ""
                    err = McpError(
                        f"complete_tasks item failed: {detail or 'no result'}",
                        code="complete",
                    )
                    self._mark_pending(state, c["entry"], err)
                    c["failed"] = True
                    self._bootstrap_failed_keys.add(c["key"])
            self._save(state)
        return True

    def _bootstrap(self, state: dict, project: dict, board: str, db_path: Path) -> bool:
        token = self.token
        now = time.time()
        cards = read_cards(db_path, include_archived=True)
        try:
            adopt_index = self._adopt_index(self.client, project["id"], state)
        except _StopTick:
            raise
        except McpError as exc:
            if exc.auth:
                raise
            msg = excerpt(f"bootstrap adopt list_tasks: {exc}", 160, token)
            self.summary["errors"].append(msg)
            self._warn_once(
                state,
                "bootstrap_adopt_failed",
                f"board={board} bootstrap adoption failed: {msg}",
            )
            return False
        tasks = state.setdefault("tasks", {})
        create_candidates: list[dict] = []
        completion_queue: list[dict] = []
        for card in cards:
            task_id = str(card["id"])
            key = f"{board}:{task_id}"
            entry = tasks.get(key)
            if isinstance(entry, dict) and entry.get("ot_id"):
                status = str(card.get("status") or "").strip()
                if (
                    status in ("done", "archived")
                    and not entry.get("adopted")
                    and not entry.get("completed")
                    and not entry.get("gone")
                    and not entry.get("rev_done")
                ):
                    try:
                        retry_due = float(entry.get("next_retry_at") or 0) <= now
                    except (TypeError, ValueError):
                        retry_due = True
                    if retry_due:
                        completion_queue.append(
                            self._bootstrap_ctx(card, entry, board, project)
                        )
                continue
            title = (
                excerpt(card.get("title") or "(untitled)", 500, token) or "(untitled)"
            )
            if self._adopt_match(adopt_index, task_id, title):
                continue
            if isinstance(entry, dict):
                try:
                    if float(entry.get("next_retry_at") or 0) > now:
                        continue
                except (TypeError, ValueError):
                    pass
            else:
                entry = {
                    "ot_id": None,
                    "status": None,
                    "section": None,
                    "seen": [],
                    "last_comment_id": 0,
                    "pending": False,
                }
                tasks[key] = entry
            create_candidates.append(self._bootstrap_ctx(card, entry, board, project))
        if create_candidates:
            self._save(state)

        max_items = max(1, int(self._cfg_float("max_items_per_call", 50)))
        use_batch = len(create_candidates) >= 2
        for start in range(0, len(create_candidates), max_items):
            chunk = create_candidates[start : start + max_items]
            if self._budget_left() <= 0.5:
                raise _StopTick("budget")
            rid = self._create_request_id(board, chunk, use_batch)
            items: list[dict] = []
            for c in chunk:
                item = {
                    "project_id": project["id"],
                    "title": c["title"],
                    "description": build_description(c["card"], token),
                    "priority": hermes_priority_to_ot(c["card"].get("priority")),
                }
                if c["ot_assignee"]:
                    item["assignee"] = c["ot_assignee"]
                if c["section_target"]:
                    section_id = (project.get("sections") or {}).get(
                        c["section_target"]
                    )
                    if section_id:
                        item["section_id"] = section_id
                items.append(item)
            try:
                res = self._write_call(
                    state,
                    "create_tasks",
                    {"client_request_id": rid, "items": items},
                    len(items),
                )
            except _StopTick:
                raise
            except McpError as exc:
                if exc.auth:
                    raise
                if exc.budget and not getattr(exc, "paced", False):
                    self._mark_batch_pending(state, chunk, exc)
                    raise _StopTick("budget")
                self._mark_batch_pending(state, chunk, exc)
                for c in chunk:
                    self._bootstrap_failed_keys.add(c["key"])
                self._log(
                    f"board={board} bootstrap create_tasks failed: "
                    f"{excerpt(str(exc), 200, token)}"
                )
                return False
            except Exception as exc:  # noqa: BLE001
                self._mark_batch_pending(state, chunk, exc)
                for c in chunk:
                    self._bootstrap_failed_keys.add(c["key"])
                self._log(
                    f"board={board} bootstrap create_tasks failed: "
                    f"{excerpt(f'{type(exc).__name__}: {exc}', 200, token)}"
                )
                return False
            results = res.get("results") if isinstance(res, dict) else None
            for i, c in enumerate(chunk):
                result = self._item_result(results, i, None)
                if (
                    self._item_ok(result, None)
                    and isinstance(result, dict)
                    and result.get("id")
                ):
                    entry = c["entry"]
                    entry["ot_id"] = str(result.get("id"))
                    entry["status"] = c["status"]
                    entry["last_status"] = c["status"]
                    entry["section"] = c["section_target"]
                    entry["assignee"] = c["ot_assignee"]
                    entry["completed"] = False
                    entry["seen"] = [f"status:{c['status']}"]
                    entry["last_comment_id"] = 0
                    entry["title"] = c["title"]
                    entry["synced_at"] = int(time.time())
                    entry["snap"] = ot_snapshot(c["card"], token, c["ot_assignee"])
                    entry["hsnap"] = hermes_snapshot(c["card"], token)
                    entry["pending"] = False
                    entry.pop("last_error", None)
                    entry.pop("attempts", None)
                    entry.pop("next_retry_at", None)
                    if c["section_target"] is None:
                        self._note_section_missing(c)
                    self.summary["created"] += 1
                    if c["status"] in ("done", "archived"):
                        completion_queue.append(c)
                else:
                    detail = ""
                    if isinstance(result, dict):
                        detail = result.get("error") or result.get("message") or ""
                    err = McpError(
                        f"create_tasks item failed: {detail or 'missing id'}",
                        code="create",
                    )
                    self._mark_pending(state, c["entry"], err)
                    c["failed"] = True
                    self._bootstrap_failed_keys.add(c["key"])
            self._save(state)
            if completion_queue:
                if not self._bootstrap_complete(state, board, completion_queue):
                    return False
                completion_queue = [
                    c
                    for c in completion_queue
                    if not c["entry"].get("completed") and not c["entry"].get("gone")
                ]
        if completion_queue:
            if not self._bootstrap_complete(state, board, completion_queue):
                return False

        for card in cards:
            task_id = str(card["id"])
            key = f"{board}:{task_id}"
            entry = tasks.get(key)
            if not isinstance(entry, dict) or not entry.get("ot_id"):
                title = (
                    excerpt(card.get("title") or "(untitled)", 500, token)
                    or "(untitled)"
                )
                if self._adopt_match(adopt_index, task_id, title):
                    continue
                return False
            status = str(card.get("status") or "").strip()
            if (
                status in ("done", "archived")
                and not entry.get("adopted")
                and not entry.get("gone")
                and not entry.get("rev_done")
                and not entry.get("completed")
            ):
                return False
        state.setdefault("meta", {})["bootstrap"] = {
            "done": True,
            "at": int(time.time()),
            "cards": len(cards),
        }
        self._save(state)
        return True

    # ---- OpenTodo -> Hermes (part 2) ---------------------------------------
    def _ot_assignee_profile_map(self) -> dict:
        return {
            str(name).strip().casefold(): profile
            for profile, name in (self.cfg.get("assignee_map") or {}).items()
            if str(name).strip()
        }

    @staticmethod
    def _ot_task_title_desc(task: dict) -> tuple[str, str]:
        text = task.get("untrusted_text")
        if not isinstance(text, dict):
            text = {}
        title = text.get("title")
        if title is None:
            title = task.get("title")
        desc = text.get("description")
        if desc is None:
            desc = task.get("description")
        return str(title or ""), str(desc or "")

    @staticmethod
    def _ot_task_assignee(task: dict) -> Optional[str]:
        text = task.get("untrusted_text")
        raw = text.get("assignee") if isinstance(text, dict) else None
        if raw is None or not str(raw).strip():
            raw = task.get("assignee")
        if raw is None:
            return None
        name = str(raw).strip()
        return name or None

    @staticmethod
    def _ot_task_priority(task: dict) -> int:
        try:
            return int(task.get("priority") or 4)
        except (TypeError, ValueError):
            return 4

    def _ot_backoff_seconds(self, attempts: int) -> float:
        base = max(0.0, self._cfg_float("retry_backoff_seconds", 15))
        cap = max(0.0, self._cfg_float("retry_backoff_max_seconds", 900))
        return min(cap, base * (2 ** max(0, int(attempts) - 1)))

    @staticmethod
    def _ot_task_due(state: dict, ot_id: str, now: float) -> bool:
        bucket = state.get("ot_tasks")
        if not isinstance(bucket, dict):
            return True
        item = bucket.get(ot_id)
        if not isinstance(item, dict):
            return True
        try:
            return float(item.get("next_retry_at") or 0) <= now
        except (TypeError, ValueError):
            return True

    def _mark_ot_pending(
        self, state: dict, ot_id: str, exc: Any, *, label: str = "create"
    ) -> None:
        bucket = state.get("ot_tasks")
        if not isinstance(bucket, dict):
            bucket = {}
            state["ot_tasks"] = bucket
        item = bucket.get(ot_id)
        if not isinstance(item, dict):
            item = {}
            bucket[ot_id] = item
        attempts = int(item.get("attempts") or 0) + 1
        detail = excerpt(str(exc), 200, self.token)
        item["pending"] = True
        item["attempts"] = attempts
        item["next_retry_at"] = time.time() + self._ot_backoff_seconds(attempts)
        item["last_error"] = detail
        item["updated_at"] = int(time.time())
        self._log(f"ot->hermes: {label} for {ot_id} failed ({detail})")
        self._save(state)

    def _defer_ot_pending(self, entry: dict, kind: str, reason: Any) -> None:
        prev = entry.get("ot_pending")
        if not isinstance(prev, dict):
            prev = {}
        attempts = int(prev.get("attempts") or 0) + 1
        entry["ot_pending"] = {
            "kind": kind,
            "attempts": attempts,
            "next_retry_at": time.time() + self._ot_backoff_seconds(attempts),
            "last_error": excerpt(str(reason), 200, self.token),
        }

    def _ot_snapshot_pair(
        self, ot_id: str, task: dict, profile: Optional[str]
    ) -> tuple[str, str, dict, dict]:
        token = self.token
        raw_title, raw_desc = self._ot_task_title_desc(task)
        title = excerpt(raw_title, 500, token) or "(untitled)"
        desc = strip_hermes_footer(raw_desc)
        desc_send = excerpt(desc, 800, token)
        body = (
            desc_send
            if desc_send
            else f"Created in OpenTodo (task {ot_id}). No description."
        )
        ot_priority = self._ot_task_priority(task)
        ot_assignee = self._ot_task_assignee(task)
        hermes_priority = ot_priority_to_hermes(ot_priority)
        snap = {
            "title": title,
            "description": _ot_norm_desc(raw_desc, token),
            "priority": int(ot_priority),
            "assignee": ot_assignee,
        }
        hsnap = {
            "title": title,
            "body": excerpt(body, 800, token),
            "priority": int(hermes_priority),
            "assignee": canonical_assignee(profile),
        }
        return title, body, snap, hsnap

    def _ot_created_entry(
        self, ot_id: str, status: str, title: str, snap: dict, hsnap: dict
    ) -> dict:
        section_key = STATUS_TO_SECTION_KEY.get(status, "todo")
        return {
            "origin": "opentodo",
            "ot_id": ot_id,
            "status": status,
            "last_status": status,
            "section": self._section_name(section_key),
            "assignee": snap.get("assignee"),
            "title": title,
            "snap": snap,
            "hsnap": hsnap,
            "seen": [f"status:{status}"],
            "last_comment_id": 0,
            "ot_comment_watermark": 0,
            "ot_seen_comments": [],
            "mirrored_ot_comment_ids": [],
            "synced_at": int(time.time()),
        }

    def _create_hermes_task(
        self,
        kb: Any,
        conn: Any,
        *,
        title: str,
        body: str,
        assignee: Optional[str],
        priority: int,
        idempotency_key: str,
        board: str,
    ) -> str:
        kwargs = {
            "title": title,
            "body": body,
            "assignee": assignee,
            "created_by": "opentodo",
            "priority": priority,
            "initial_status": "ready",
            "idempotency_key": idempotency_key,
            "workspace_kind": "scratch",
            "board": board,
        }
        try:
            card_id = kb.create_task(conn, **kwargs)
        except ValueError as exc:
            if "initial_status" not in str(exc):
                raise
            # shortcut: hermes kanban_db only accepts running/blocked as initial_status;
            # "running" with no parents lands as ready. Drop once hermes accepts ready.
            kwargs["initial_status"] = "running"
            card_id = kb.create_task(conn, **kwargs)
        if not card_id:
            raise RuntimeError("create_task returned no id")
        return str(card_id)

    def _create_ot_card(
        self, kb: Any, kbc: Any, board: str, ot_id: str, task: dict, *, profile: str
    ) -> tuple[str, dict]:
        title, body, snap, hsnap = self._ot_snapshot_pair(ot_id, task, profile)
        hermes_priority = int(hsnap.get("priority") or 0)
        with kbc.connect_closing(db_path=self.db_path) as conn:
            card_id = self._create_hermes_task(
                kb,
                conn,
                title=title,
                body=body,
                assignee=profile,
                priority=hermes_priority,
                idempotency_key=f"opentodo:{ot_id}",
                board=board,
            )
        status = "ready"
        row = None
        try:
            rows = read_cards(self.db_path, card_id, include_archived=True)
            if rows:
                row = rows[0]
        except Exception:  # noqa: BLE001 - fall back to synthetic values
            row = None
        if isinstance(row, dict):
            status = str(row.get("status") or "ready")
            hsnap = hermes_snapshot(row, self.token)
            title = excerpt(row.get("title") or title, 500, self.token) or "(untitled)"
        return card_id, self._ot_created_entry(ot_id, status, title, snap, hsnap)

    def _complete_ot_mirror(
        self, board: str, card_id: str, ot_id: str, task: dict
    ) -> tuple[bool, str, str]:
        completed_at = task.get("completed_at")
        stamp = f", {completed_at}" if completed_at else ""
        result_text = f"Completed in OpenTodo by Mohamed (mirrored task {ot_id}{stamp})"
        metadata = {
            "reverse_sync": True,
            "source": PLUGIN_NAME,
            "opentodo_task_id": ot_id,
            "opentodo_completed_at": completed_at,
        }
        try:
            _SUPPRESS_TASK_HOOKS.add(card_id)
            ok, reason = self.complete_card(board, card_id, result_text, metadata)
        except Exception as exc:  # noqa: BLE001 - never escape
            ok, reason = False, f"{type(exc).__name__}: {exc}"
        finally:
            _SUPPRESS_TASK_HOOKS.discard(card_id)
        return bool(ok), str(reason or ""), result_text

    def _mark_ot_backfill_completed(
        self, state: dict, entry: dict, ot_id: str, result_text: str
    ) -> None:
        now = int(time.time())
        entry["completed"] = True
        entry["rev_done"] = now
        entry["rev_done_reason"] = "reverse_completed"
        entry["rev_result"] = result_text
        entry["status"] = "done"
        entry["last_status"] = "done"
        entry["section"] = self._section_name("done")
        entry["seen"] = ["status:done"]
        entry["synced_at"] = now
        entry["reverse_pending"] = False
        for flag in (
            "reverse_pending_error",
            "reverse_pending_since",
            "pending",
            "last_error",
            "attempts",
            "next_retry_at",
            "ot_pending",
        ):
            entry.pop(flag, None)
        bucket = state.get("ot_tasks")
        if isinstance(bucket, dict):
            bucket.pop(ot_id, None)

    def _mark_ot_backfill_hermes_done(
        self,
        state: dict,
        entry: dict,
        ot_id: str,
        status: str,
        result: str = "",
    ) -> None:
        now = int(time.time())
        entry["completed"] = True
        entry["rev_done"] = now
        entry["rev_done_reason"] = f"hermes_{status}"
        entry["rev_result"] = str(result or "")
        entry["status"] = status
        entry["last_status"] = status
        entry["section"] = self._section_name("done")
        entry["seen"] = [f"status:{status}"]
        entry["synced_at"] = now
        entry["reverse_pending"] = False
        for flag in (
            "reverse_pending_error",
            "reverse_pending_since",
            "pending",
            "last_error",
            "attempts",
            "next_retry_at",
            "ot_pending",
        ):
            entry.pop(flag, None)
        bucket = state.get("ot_tasks")
        if isinstance(bucket, dict):
            bucket.pop(ot_id, None)
        self._save(state)

    def _list_ot_tasks(
        self, state: dict, project_id: str, *, include_completed: bool
    ) -> tuple[list[dict], bool]:
        tasks: list[dict] = []
        cursor: Optional[str] = None
        complete = True
        for _ in range(10):
            if self._budget_left() <= 0.3:
                complete = False
                break
            args: dict = {
                "project_id": project_id,
                "include_completed": bool(include_completed),
                "limit": 200,
            }
            if cursor:
                args["cursor"] = cursor
            res = self._call_tool(state, self.client, "list_tasks", args)
            for task in res.get("tasks") or []:
                if isinstance(task, dict):
                    tasks.append(task)
            cursor = res.get("next_cursor")
            if not cursor:
                break
        else:
            # Exhausted the 10-page cap while more pages remained.
            complete = False
        return tasks, complete

    def _ot_section_noop(
        self,
        state: dict,
        key: str,
        entry: dict,
        task: dict,
        status: str,
        sections: dict,
        section_id_to_name: dict,
    ) -> None:
        if status in ("done", "archived") or task.get("completed"):
            return
        expected_name = self._section_name(STATUS_TO_SECTION_KEY.get(status, "todo"))
        expected_id = sections.get(expected_name)
        if expected_id is None:
            return
        sid = task.get("section_id")
        if sid is None:
            return
        if str(sid or "") == str(expected_id):
            return
        ot_section = section_id_to_name.get(str(sid)) if sid is not None else None
        entry["section"] = ot_section or (str(sid) if sid is not None else None)
        open_names = {
            self._section_name(k)
            for k in (
                "triage",
                "todo",
                "scheduled",
                "ready",
                "running",
                "blocked",
                "review",
            )
        }
        if ot_section in open_names and not entry.get("section_noop"):
            self._log(
                f"section_noop: {key} moved to {ot_section} in OpenTodo; "
                f"Hermes status {status} keeps {expected_name}"
            )
            entry["section_noop"] = int(time.time())
            self.summary["section_noop"] += 1
        self._save(state)

    @staticmethod
    def _comment_id_num(cid: Any) -> Optional[int]:
        if cid is None:
            return None
        try:
            return int(str(cid).strip())
        except (TypeError, ValueError):
            return None

    def _ot_merge(
        self,
        state: dict,
        board: str,
        key: str,
        entry: dict,
        card: dict,
        list_task: dict,
        task_full: dict,
        ot_assignee_to_profile: dict,
        kb: Any,
        kbc: Any,
    ) -> None:
        token = self.token
        base = entry.get("snap")
        hbase = entry.get("hsnap")
        if not isinstance(base, dict) or not isinstance(hbase, dict):
            return
        combined = dict(list_task)
        for k, v in (task_full or {}).items():
            if k == "untrusted_text" and isinstance(v, dict):
                base_text = combined.get("untrusted_text")
                merged_text = dict(base_text) if isinstance(base_text, dict) else {}
                for tk, tv in v.items():
                    if tv is not None:
                        merged_text[tk] = tv
                combined["untrusted_text"] = merged_text
            elif v is not None:
                combined[k] = v
        raw_title, raw_desc = self._ot_task_title_desc(combined)
        ot_now = {
            "title": excerpt(raw_title, 500, token) or "(untitled)",
            "description": _ot_norm_desc(raw_desc, token),
            "priority": self._ot_task_priority(combined),
            "assignee": self._ot_task_assignee(combined),
        }
        desc_send = excerpt(strip_hermes_footer(raw_desc), 800, token)
        try:
            base_priority = int(base.get("priority"))
        except (TypeError, ValueError):
            base_priority = ot_now["priority"]
        base_ot = {
            "title": base.get("title"),
            "description": _ot_norm_desc(base.get("description"), token),
            "priority": base_priority,
            "assignee": base.get("assignee"),
        }
        hermes_now = hermes_snapshot(card, token)
        hermes_vals = {
            "title": hermes_now.get("title"),
            "description": hermes_now.get("body"),
            "priority": hermes_now.get("priority"),
            "assignee": hermes_now.get("assignee"),
        }
        hbase_vals = {
            "title": hbase.get("title"),
            "description": hbase.get("body"),
            "priority": hbase.get("priority"),
            "assignee": hbase.get("assignee"),
        }
        apply = {
            "title": False,
            "description": False,
            "priority": False,
            "assignee": False,
        }
        state_changed = False
        for field in ("title", "description", "priority", "assignee"):
            ot_changed = ot_now[field] != base_ot[field]
            hermes_changed = hermes_vals[field] != hbase_vals[field]
            if ot_changed and not hermes_changed:
                apply[field] = True
            elif ot_changed and hermes_changed:
                conflicts = entry.get("ot_conflict_fields")
                if not isinstance(conflicts, list):
                    conflicts = []
                    entry["ot_conflict_fields"] = conflicts
                if field not in conflicts:
                    conflicts.append(field)
                    self._log(
                        f"conflict: {key} {field} changed on both sides; Hermes wins"
                    )
                    self.summary["conflicts"] += 1
                    state_changed = True
                if base.get(field) != ot_now[field]:
                    state_changed = True
                base[field] = ot_now[field]

        edit_kwargs: dict = {}
        if apply["title"]:
            edit_kwargs["title"] = ot_now["title"]
        if apply["description"]:
            edit_kwargs["body"] = desc_send
        if apply["priority"]:
            edit_kwargs["priority"] = ot_priority_to_hermes(ot_now["priority"])
        apply_assignee = apply["assignee"]
        profile: Optional[str] = None
        if apply_assignee:
            raw_assignee = ot_now.get("assignee")
            if raw_assignee is None:
                profile = None
            else:
                profile = ot_assignee_to_profile.get(
                    str(raw_assignee).strip().casefold()
                )
                if not profile:
                    apply_assignee = False
                    if entry.get("ot_unmapped_assignee") != raw_assignee:
                        entry["ot_unmapped_assignee"] = raw_assignee
                        state_changed = True
                        self._log(
                            f"ot->hermes: {key} assignee "
                            f"{excerpt(str(raw_assignee), 80, token)} has no Hermes"
                            " profile; not reassigned"
                        )

        applied = {
            "title": False,
            "description": False,
            "priority": False,
            "assignee": False,
        }
        deferred = False
        if edit_kwargs or apply_assignee:
            card_id = key[len(f"{board}:") :]
            try:
                with kbc.connect_closing(db_path=self.db_path) as conn:
                    if apply_assignee:
                        refused = ""
                        _SUPPRESS_TASK_HOOKS.add(card_id)
                        try:
                            ok_assign = bool(kb.reassign_task(conn, card_id, profile))
                            if not ok_assign:
                                refused = "card is running or reassignment refused"
                        except RuntimeError as exc:
                            refused = excerpt(str(exc), 120, token) or "card is running"
                        finally:
                            _SUPPRESS_TASK_HOOKS.discard(card_id)
                        if refused:
                            self._defer_ot_pending(entry, "assignee", refused)
                            self._log(
                                f"ot->hermes: {key} assignee deferred "
                                f"({excerpt(refused, 120, token)})"
                            )
                            deferred = True
                        else:
                            applied["assignee"] = True
                    if not deferred and edit_kwargs:
                        _SUPPRESS_TASK_HOOKS.add(card_id)
                        try:
                            ok_edit = bool(kb.edit_task(conn, card_id, **edit_kwargs))
                        finally:
                            _SUPPRESS_TASK_HOOKS.discard(card_id)
                        if ok_edit:
                            applied["title"] = "title" in edit_kwargs
                            applied["description"] = "body" in edit_kwargs
                            applied["priority"] = "priority" in edit_kwargs
                        else:
                            self._defer_ot_pending(entry, "edit", "edit_task refused")
                            self._log(
                                f"ot->hermes: {key} edit deferred (edit_task refused)"
                            )
                            deferred = True
            except Exception as exc:  # noqa: BLE001 - never escape
                detail = excerpt(f"{type(exc).__name__}: {exc}", 160, token)
                self._defer_ot_pending(entry, "edit", detail)
                self._log(f"ot->hermes: {key} update failed ({detail})")
                applied = {field: False for field in applied}
                deferred = True
        if deferred:
            state_changed = True

        applied_any = any(applied.values())
        if applied["title"]:
            base["title"] = ot_now["title"]
            hbase["title"] = excerpt(ot_now["title"], 500, token) or "(untitled)"
            entry["title"] = hbase["title"]
        if applied["description"]:
            base["description"] = ot_now["description"]
            hbase["body"] = ot_now["description"]
        if applied["priority"]:
            base["priority"] = ot_now["priority"]
            hbase["priority"] = ot_priority_to_hermes(ot_now["priority"])
        if applied["assignee"]:
            base["assignee"] = ot_now["assignee"]
            hbase["assignee"] = canonical_assignee(profile)
            entry["assignee"] = ot_now["assignee"]
            entry.pop("ot_unmapped_assignee", None)
        if applied_any:
            self.summary["ot_updated"] += 1
            state_changed = True
        if not deferred and entry.get("ot_pending"):
            entry.pop("ot_pending", None)
            state_changed = True
        if state_changed:
            self._save(state)

    def _ot_comments(
        self,
        state: dict,
        key: str,
        entry: dict,
        card_id: str,
        task_full: dict,
        kb: Any,
        kbc: Any,
    ) -> None:
        token = self.token
        comments = task_full.get("comments")
        if not isinstance(comments, list):
            nested = task_full.get("task")
            comments = nested.get("comments") if isinstance(nested, dict) else None
        if not isinstance(comments, list) or not comments:
            return
        seen_list = entry.get("ot_seen_comments")
        seen_list = [str(x) for x in seen_list] if isinstance(seen_list, list) else []
        mirrored = entry.get("mirrored_ot_comment_ids")
        mirrored = [str(x) for x in mirrored] if isinstance(mirrored, list) else []
        seen_set = set(seen_list)
        mirrored_set = set(mirrored)
        try:
            initial_watermark = int(entry.get("ot_comment_watermark") or 0)
        except (TypeError, ValueError):
            initial_watermark = 0
        changed = False

        def advance_watermark(num_val: Optional[int]) -> None:
            nonlocal changed
            if num_val is None:
                return
            try:
                current = int(entry.get("ot_comment_watermark") or 0)
            except (TypeError, ValueError):
                current = 0
            if num_val > current:
                entry["ot_comment_watermark"] = num_val
                changed = True

        def mark_seen(cid_str: str) -> None:
            nonlocal seen_list, changed
            if not cid_str or cid_str in seen_set:
                return
            seen_list.append(cid_str)
            seen_set.add(cid_str)
            seen_list = seen_list[-80:]
            entry["ot_seen_comments"] = seen_list
            changed = True

        for comment in comments:
            if not isinstance(comment, dict):
                continue
            cid = comment.get("id")
            cid_str = str(cid) if cid is not None else ""
            num = self._comment_id_num(cid)
            if cid_str and (cid_str in seen_set or cid_str in mirrored_set):
                advance_watermark(num)
                continue
            if num is not None and num <= initial_watermark:
                continue
            text = comment.get("untrusted_text")
            if not isinstance(text, dict):
                text = {}
            author = str(text.get("author") or "OpenTodo")
            body = str(text.get("body") or "")
            stripped = body.lstrip()
            mirror_shape = (
                stripped.startswith("**") and "**: " in stripped[:120]
            ) or stripped.startswith(
                (
                    "Working: ",
                    "Blocked: ",
                    "Review: ",
                    "Completed",
                    "Profile: ",
                )
            )
            if not body.strip() or mirror_shape:
                mark_seen(cid_str)
                advance_watermark(num)
                continue
            comment_body = f"[OpenTodo] {author}: {excerpt(body, 1500, token)}"
            try:
                with kbc.connect_closing(db_path=self.db_path) as conn:
                    _SUPPRESS_TASK_HOOKS.add(card_id)
                    try:
                        kb.add_comment(
                            conn, card_id, author="opentodo", body=comment_body
                        )
                    finally:
                        _SUPPRESS_TASK_HOOKS.discard(card_id)
            except Exception as exc:  # noqa: BLE001 - never escape
                detail = excerpt(f"{type(exc).__name__}: {exc}", 160, token)
                self._log(f"ot->hermes: {key} comment {cid_str} failed ({detail})")
                self._defer_ot_pending(entry, "comment", detail)
                self._save(state)
                return
            mark_seen(cid_str)
            advance_watermark(num)
            self.summary["ot_commented"] += 1
        if changed:
            self._save(state)

    def _ot_backfill(
        self,
        state: dict,
        board: str,
        kb: Any,
        kbc: Any,
        completed_tasks: list[dict],
        board_entries: dict,
        mapped_ot_ids: set,
        ot_assignee_to_profile: dict,
        list_complete: bool = True,
    ) -> None:
        prefix = f"{board}:"
        all_ok = True
        cut_short = False
        for task in completed_tasks:
            if self._budget_left() <= 0.3:
                cut_short = True
                break
            ot_id = str(task.get("id") or "")
            if not ot_id:
                continue
            existing = board_entries.get(ot_id)
            if existing is not None:
                key, entry = existing
                if (
                    entry.get("origin") != "opentodo"
                    or entry.get("rev_done")
                    or entry.get("gone")
                ):
                    continue
                if not self._ot_task_due(state, ot_id, time.time()):
                    all_ok = False
                    continue
                card_id = key[len(prefix) :]
                card = next(
                    (
                        c
                        for c in read_cards(
                            self.db_path, card_id, include_archived=True
                        )
                        if str(c.get("id")) == card_id
                    ),
                    None,
                )
                if card is None:
                    continue
                card_status = str(card.get("status") or "").strip()
                if card_status in ("done", "archived"):
                    self._mark_ot_backfill_hermes_done(
                        state, entry, ot_id, card_status, str(card.get("result") or "")
                    )
                    continue
                ok, reason, result_text = self._complete_ot_mirror(
                    board, card_id, ot_id, task
                )
                if not ok:
                    self._mark_ot_pending(
                        state, ot_id, reason or "completion failed", label="complete"
                    )
                    all_ok = False
                    continue
                if not isinstance(entry.get("snap"), dict) or not isinstance(
                    entry.get("hsnap"), dict
                ):
                    assignee = self._ot_task_assignee(task)
                    profile = ot_assignee_to_profile.get(
                        str(assignee or "").strip().casefold()
                    )
                    if not profile:
                        old = entry.get("hsnap")
                        profile = (
                            canonical_assignee(old.get("assignee"))
                            if isinstance(old, dict)
                            else None
                        )
                    _title, _body, snap, hsnap = self._ot_snapshot_pair(
                        ot_id, task, profile
                    )
                    entry["snap"] = snap
                    entry["hsnap"] = hsnap
                self._mark_ot_backfill_completed(state, entry, ot_id, result_text)
                self._save(state)
                continue
            _raw_title, raw_desc = self._ot_task_title_desc(task)
            if has_hermes_footer(raw_desc):
                continue
            if ot_id in mapped_ot_ids:
                continue
            assignee = self._ot_task_assignee(task)
            if not assignee:
                continue
            profile = ot_assignee_to_profile.get(assignee.strip().casefold())
            if not profile:
                continue
            if not self._ot_task_due(state, ot_id, time.time()):
                all_ok = False
                continue
            try:
                card_id, entry = self._create_ot_card(
                    kb, kbc, board, ot_id, task, profile=profile
                )
            except Exception as exc:  # noqa: BLE001 - never escape
                self._mark_ot_pending(state, ot_id, exc, label="create")
                all_ok = False
                continue
            key = f"{board}:{card_id}"
            state.setdefault("tasks", {})[key] = entry
            board_entries[ot_id] = (key, entry)
            mapped_ot_ids.add(ot_id)
            self.summary["ot_created"] += 1
            self._save(state)
            ok, reason, result_text = self._complete_ot_mirror(
                board, card_id, ot_id, task
            )
            if not ok:
                card_row = next(
                    (
                        c
                        for c in read_cards(
                            self.db_path, card_id, include_archived=True
                        )
                        if str(c.get("id")) == card_id
                    ),
                    None,
                )
                card_status = (
                    str(card_row.get("status") or "").strip()
                    if isinstance(card_row, dict)
                    else ""
                )
                if card_status in ("done", "archived"):
                    self._mark_ot_backfill_hermes_done(
                        state,
                        entry,
                        ot_id,
                        card_status,
                        str(card_row.get("result") or ""),
                    )
                    continue
                self._mark_ot_pending(
                    state, ot_id, reason or "completion failed", label="complete"
                )
                all_ok = False
                continue
            self._mark_ot_backfill_completed(state, entry, ot_id, result_text)
            self._save(state)
        if all_ok and not cut_short and list_complete:
            migrations = state.setdefault("meta", {}).setdefault("migrations", {})
            migrations["v040_ot_backfill"] = True
            self._save(state)

    def ot_to_hermes_pass(self, state: dict, project: dict, board: str) -> None:
        if self._budget_left() <= 0.3:
            return
        kb, kbc = _load_hermes_kanban_api()
        if kb is None or kbc is None:
            self._warn_once(
                state,
                "ot_hermes_api_unavailable",
                "ot->hermes: Hermes kanban API unavailable; OpenTodo changes not mirrored",
            )
            return
        token = self.token
        meta = state.get("meta") if isinstance(state.get("meta"), dict) else {}
        migrations = (
            meta.get("migrations") if isinstance(meta.get("migrations"), dict) else {}
        )
        backfill_done = bool(migrations.get("v040_ot_backfill"))
        try:
            tasks, list_complete = self._list_ot_tasks(
                state,
                str(project.get("id")),
                include_completed=not backfill_done,
            )
        except _StopTick:
            raise
        except McpError as exc:
            if exc.auth:
                raise
            self.summary["errors"].append(excerpt(f"ot list_tasks: {exc}", 160, token))
            return
        open_tasks = [t for t in tasks if not t.get("completed")]
        completed_tasks = (
            [t for t in tasks if t.get("completed")] if not backfill_done else []
        )
        cards_by_id = {str(c.get("id")): c for c in read_cards(self.db_path)}
        mapped_ot_ids: set = set()
        board_entries: dict = {}
        prefix = f"{board}:"
        tasks_state = state.get("tasks")
        if isinstance(tasks_state, dict):
            for key, entry in tasks_state.items():
                if not isinstance(entry, dict) or not entry.get("ot_id"):
                    continue
                oid = str(entry["ot_id"])
                mapped_ot_ids.add(oid)
                if str(key).startswith(prefix):
                    board_entries[oid] = (str(key), entry)
        ot_assignee_to_profile = self._ot_assignee_profile_map()
        if not backfill_done:
            self._ot_backfill(
                state,
                board,
                kb,
                kbc,
                completed_tasks,
                board_entries,
                mapped_ot_ids,
                ot_assignee_to_profile,
                list_complete,
            )
        # A1: create Hermes cards for unmapped open OpenTodo tasks.
        for task in open_tasks:
            if self._budget_left() <= 0.3:
                break
            ot_id = str(task.get("id") or "")
            if not ot_id or ot_id in mapped_ot_ids:
                continue
            _raw_title, raw_desc = self._ot_task_title_desc(task)
            if has_hermes_footer(raw_desc):
                continue
            assignee = self._ot_task_assignee(task)
            if not assignee:
                continue
            profile = ot_assignee_to_profile.get(assignee.strip().casefold())
            if not profile:
                continue
            if not self._ot_task_due(state, ot_id, time.time()):
                continue
            try:
                card_id, entry = self._create_ot_card(
                    kb, kbc, board, ot_id, task, profile=profile
                )
            except Exception as exc:  # noqa: BLE001 - never escape
                self._mark_ot_pending(state, ot_id, exc, label="create")
                continue
            key = f"{board}:{card_id}"
            state.setdefault("tasks", {})[key] = entry
            board_entries[ot_id] = (key, entry)
            mapped_ot_ids.add(ot_id)
            bucket = state.get("ot_tasks")
            if isinstance(bucket, dict):
                bucket.pop(ot_id, None)
            self.summary["ot_created"] += 1
            self._save(state)
        # B/C2/E: mapped open tasks — section moves, three-way edit merge, comments.
        sections = project.get("sections") or {}
        section_id_to_name = {str(v): k for k, v in sections.items()}
        get_task_count = 0
        max_get = max(1, int(self.cfg.get("max_tasks_per_tick") or 25))
        candidates: list[tuple[str, str, dict, dict]] = []
        for task in open_tasks:
            ot_id = str(task.get("id") or "")
            if not ot_id or ot_id not in mapped_ot_ids:
                continue
            existing = board_entries.get(ot_id)
            if existing is None:
                continue
            key, entry = existing
            if entry.get("gone"):
                continue
            pending = entry.get("ot_pending")
            if isinstance(pending, dict):
                try:
                    if float(pending.get("next_retry_at") or 0) > time.time():
                        continue
                except (TypeError, ValueError):
                    pass
            candidates.append((key, ot_id, task, entry))
        candidates.sort(key=lambda item: item[1])
        if len(candidates) > max_get:
            meta_obj = state.get("meta")
            cursor = (
                meta_obj.get("ot_get_cursor") if isinstance(meta_obj, dict) else None
            )
            if cursor:
                start = 0
                for idx, item in enumerate(candidates):
                    if item[1] > str(cursor):
                        start = idx
                        break
                if start:
                    candidates = candidates[start:] + candidates[:start]
        truncated = False
        last_processed_ot_id: Optional[str] = None
        for key, ot_id, task, entry in candidates:
            if self._budget_left() <= 0.3:
                truncated = True
                break
            task_id = key[len(prefix) :]
            card = cards_by_id.get(task_id)
            status = (
                str(card.get("status") or "").strip() if isinstance(card, dict) else ""
            )
            if isinstance(card, dict):
                self._ot_section_noop(
                    state, key, entry, task, status, sections, section_id_to_name
                )
            if (
                not isinstance(card, dict)
                or status in ("done", "archived")
                or entry.get("rev_done")
            ):
                last_processed_ot_id = ot_id
                continue
            if self._budget_left() <= 0.5:
                truncated = True
                break
            if get_task_count >= max_get:
                truncated = True
                break
            get_task_count += 1
            last_processed_ot_id = ot_id
            try:
                res = self._call_tool(state, self.client, "get_task", {"id": ot_id})
            except _StopTick:
                raise
            except McpError as exc:
                if exc.auth:
                    raise
                self.summary["errors"].append(
                    excerpt(f"ot get_task: {exc}", 160, token)
                )
                continue
            if isinstance(res, dict) and isinstance(res.get("task"), dict):
                task_full = res["task"]
            elif isinstance(res, dict):
                task_full = res
            else:
                continue
            self._ot_merge(
                state,
                board,
                key,
                entry,
                card,
                task,
                task_full,
                ot_assignee_to_profile,
                kb,
                kbc,
            )
            self._ot_comments(state, key, entry, task_id, res, kb, kbc)
        meta_obj = state.get("meta")
        if truncated:
            if last_processed_ot_id is not None:
                state.setdefault("meta", {})["ot_get_cursor"] = last_processed_ot_id
                self._save(state)
        elif isinstance(meta_obj, dict) and "ot_get_cursor" in meta_obj:
            meta_obj.pop("ot_get_cursor", None)
            self._save(state)

    # ---- reverse sync: OpenTodo-side done -> Hermes card complete ----------
    def _all_ot_tasks(self, state: dict, project_id: str) -> tuple[dict, dict]:
        """OpenTodo task id -> task, and id -> completed_at for completed ones."""
        all_tasks: dict = {}
        completed: dict = {}
        cursor: Optional[str] = None
        for _ in range(10):
            args: dict = {
                "project_id": project_id,
                "include_completed": True,
                "limit": 200,
            }
            if cursor:
                args["cursor"] = cursor
            res = self._call_tool(state, self.client, "list_tasks", args)
            for task in res.get("tasks") or []:
                if not isinstance(task, dict):
                    continue
                tid = str(task.get("id") or "")
                if not tid:
                    continue
                all_tasks[tid] = task
                if task.get("completed"):
                    completed[tid] = task.get("completed_at")
            cursor = res.get("next_cursor")
            if not cursor or self._budget_left() <= 1.0:
                break
        return all_tasks, completed

    def _complete_hermes_card(
        self, board: str, task_id: str, result_text: str, metadata: dict
    ) -> tuple[bool, str]:
        """Complete a Hermes card via the supported kanban API (never raw SQL).

        Primary: ``hermes_cli.kanban_db.complete_task`` on a ``connect_closing``
        connection — the same call ``hermes kanban complete`` makes. Fallback when
        hermes_cli is not importable: the ``hermes kanban complete`` CLI.
        ``force`` is never passed; running cards are filtered out before this.
        """
        kb, kbc = _load_hermes_kanban_api()
        if kb is not None and kbc is not None:
            try:
                with kbc.connect_closing(db_path=self.db_path) as conn:
                    ok = kb.complete_task(
                        conn,
                        task_id,
                        result=result_text,
                        summary=result_text,
                        metadata=metadata,
                        force=False,
                    )
                if ok:
                    return True, "completed"
                return (
                    False,
                    "refused by kanban API (status not completable or open parents)",
                )
            except kb.LiveClaimError:
                return False, "live worker claim on the card"
            except kb.EmptyCompletionError as exc:
                return False, f"empty completion: {excerpt(str(exc), 200, self.token)}"
            except Exception as exc:  # noqa: BLE001
                log_line(
                    self.cfg,
                    f"reverse: kanban API call failed ({type(exc).__name__})",
                )
                return False, excerpt(
                    f"kanban API error: {type(exc).__name__}: {exc}",
                    200,
                    self.token,
                )
        elif kb is not None or kbc is not None:
            return False, "hermes kanban API unavailable"
        exe = shutil.which("hermes")
        if not exe:
            return False, "hermes CLI not found"
        cmd = [
            exe,
            "kanban",
            "--board",
            str(board),
            "complete",
            task_id,
            "--result",
            result_text,
            "--summary",
            result_text,
            "--metadata",
            json.dumps(metadata, sort_keys=True),
        ]
        timeout = max(
            1.0,
            min(
                self._cfg_float("cli_timeout_seconds", 30),
                self._budget_left(),
            ),
        )
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        except Exception as exc:  # noqa: BLE001
            return False, excerpt(
                f"CLI error: {type(exc).__name__}: {exc}", 200, self.token
            )
        if proc.returncode == 0:
            return True, "completed"
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()
        return False, excerpt(
            tail[-1] if tail else f"CLI exit {proc.returncode}", 200, self.token
        )

    def _reopen_hermes_card(self, board: str, task_id: str) -> tuple[bool, str]:
        """Reopen a Hermes card via the dashboard plugin API (never raw SQL)."""
        mod = sys.modules.get("hermes_dashboard_plugin_kanban")
        if mod is None:
            root = hermes_root() / "hermes-agent"
            if str(root) not in sys.path:
                sys.path.insert(0, str(root))
            path = hermes_root() / "hermes-agent/plugins/kanban/dashboard/plugin_api.py"
            if not path.exists():
                return False, "dashboard plugin API not found"
            try:
                spec = importlib.util.spec_from_file_location(
                    "hermes_dashboard_plugin_kanban", path
                )
                if spec is None or spec.loader is None:
                    return False, "dashboard plugin API not loadable"
                mod = importlib.util.module_from_spec(spec)
                sys.modules["hermes_dashboard_plugin_kanban"] = mod
                try:
                    spec.loader.exec_module(mod)
                except Exception:
                    sys.modules.pop("hermes_dashboard_plugin_kanban", None)
                    raise
            except Exception as exc:  # noqa: BLE001
                return False, excerpt(f"{type(exc).__name__}: {exc}", 160, self.token)
        update_task = getattr(mod, "update_task", None)
        body_cls = getattr(mod, "UpdateTaskBody", None)
        if not callable(update_task) or body_cls is None:
            return False, "dashboard plugin update_task unavailable"
        try:
            _SUPPRESS_TASK_HOOKS.add(task_id)
            try:
                update_task(task_id, body_cls(status="todo"), board=board)
            finally:
                _SUPPRESS_TASK_HOOKS.discard(task_id)
            return True, "reopened"
        except Exception as exc:  # noqa: BLE001
            return False, excerpt(f"{type(exc).__name__}: {exc}", 160, self.token)

    def reverse_pass(
        self,
        state: dict,
        project: dict,
        board: str,
        *,
        enabled: Optional[bool] = None,
    ) -> None:
        """Complete Hermes cards whose mirrored OpenTodo task was completed in OpenTodo.

        Direction guard: only cards whose Hermes status is not ``done`` are
        candidates; plugin-driven completions (``complete_on_done``) always leave
        the Hermes card ``done`` first, so they are marked ``rev_done`` no-op and
        never re-processed. Running cards are protected: the completion is
        deferred (``reverse_pending``) until the active worker claim is released —
        the plugin never completes a running card and never kills a worker.
        """
        run_reverse = (
            bool(self.cfg.get("reverse_sync", True))
            if enabled is None
            else bool(enabled)
        )
        if not run_reverse:
            return
        if self.db_path is None or not self.db_path.exists():
            return
        now = int(time.time())
        changed = False
        cards_by_id = {str(c.get("id")): c for c in read_cards(self.db_path)}
        candidates: list[tuple[str, dict, str, dict]] = []
        reopen_entries: list[tuple[str, dict, str, str]] = []
        untick_entries: list[tuple[str, dict, str]] = []
        prefix = f"{board}:"
        for key, entry in (state.get("tasks") or {}).items():
            if not isinstance(entry, dict) or not entry.get("ot_id"):
                continue
            if not str(key).startswith(prefix):
                continue
            if entry.get("gone"):
                continue  # its OpenTodo task was deleted
            if entry.get("rev_done"):
                reason = str(entry.get("rev_done_reason") or "")
                if reason == "reverse_completed":
                    reopen_entries.append(
                        (
                            str(key),
                            entry,
                            str(key)[len(prefix) :],
                            str(entry["ot_id"]),
                        )
                    )
                elif reason.startswith("hermes_") and not entry.get(
                    "ot_untick_ignored"
                ):
                    untick_entries.append((str(key), entry, str(entry["ot_id"])))
                continue  # already closed: untick/reopen handled below
            if (
                entry.get("reopen_ot_id")
                and str(entry.get("reopen_ot_id")) == str(entry.get("ot_id"))
                and entry.get("reopen_source") != "opentodo"
            ):
                # Card was reopened by hand; the same completed OpenTodo task
                # must not re-complete it again.
                continue
            task_id = str(key)[len(prefix) :]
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
                    self._log(
                        f"reverse: {key} is running; OpenTodo completion deferred"
                    )
                    changed = True
                self.summary["reverse_pending"] += 1
                continue
            candidates.append((str(key), entry, task_id, card))
        if not candidates and not reopen_entries and not untick_entries:
            if changed:
                self._save(state)
            return
        try:
            all_tasks, completed = self._all_ot_tasks(state, str(project.get("id")))
        except McpError as exc:
            if exc.auth:
                raise
            self.summary["errors"].append(
                excerpt(f"reverse list_tasks: {exc}", 160, self.token)
            )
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
            result_text = (
                f"Completed in OpenTodo by Mohamed (mirrored task {ot_id}{stamp})"
            )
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
                safe_reason = excerpt(str(reason), 160, self.token)
                if not entry.get("reverse_pending"):
                    self._log(
                        f"reverse: cannot complete {key} from OpenTodo yet ({safe_reason}); will retry"
                    )
                entry["reverse_pending"] = True
                entry["reverse_pending_since"] = (
                    entry.get("reverse_pending_since") or now
                )
                entry["reverse_pending_error"] = safe_reason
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
            entry.pop("reopen_source", None)
            entry.pop("reopen_ot_id", None)
            entry["pending"] = False
            entry.pop("last_error", None)
            entry.pop("attempts", None)
            entry.pop("next_retry_at", None)
            entry["synced_at"] = now
            self.summary["reverse_completed"] += 1
            self._log(
                f"reverse: completed Hermes card {key} from OpenTodo task {ot_id}"
            )
            changed = True
            self._save(state)
        for key, entry, ot_id in untick_entries:
            task = all_tasks.get(ot_id)
            if task is None or task.get("completed"):
                continue
            if entry.get("ot_untick_ignored"):
                continue
            self._log(
                f"reverse: OpenTodo task {ot_id} unticked for Hermes-origin "
                f"completion {key}; ignoring (Hermes completed it)"
            )
            entry["ot_untick_ignored"] = now
            self.summary["ot_untick_ignored"] += 1
            changed = True
            self._save(state)
        for key, entry, task_id, ot_id in reopen_entries:
            task = all_tasks.get(ot_id)
            if task is None or task.get("completed"):
                continue
            card = cards_by_id.get(task_id)
            if card is None:
                continue
            pending = entry.get("ot_pending")
            if isinstance(pending, dict) and pending.get("kind") == "reopen":
                try:
                    if float(pending.get("next_retry_at") or 0) > time.time():
                        continue
                except (TypeError, ValueError):
                    pass
            if self._budget_left() <= 0.3:
                break
            status = str(card.get("status") or "").strip()
            if status == "running":
                was_pending = isinstance(pending, dict) and (
                    pending.get("kind") == "reopen"
                )
                self._defer_ot_pending(entry, "reopen", "hermes card is running")
                if not was_pending:
                    self._log(f"reverse: cannot reopen {key} while running; deferred")
                changed = True
                self._save(state)
                continue
            if status != "done":
                # Already reopened (todo) or archived: forward sync handles the
                # reopen bookkeeping; never call the dashboard API here.
                continue
            ok, reason = self._reopen_hermes_card(board, task_id)
            if ok:
                for flag in (
                    "rev_done",
                    "rev_done_reason",
                    "rev_result",
                    "ot_pending",
                    "reverse_pending_error",
                    "reverse_pending_since",
                    "ot_reopen_failed_logged",
                    "ot_reopen_comment_at",
                ):
                    entry.pop(flag, None)
                entry["reverse_pending"] = False
                entry["completed"] = False
                entry["status"] = "todo"
                entry["last_status"] = "todo"
                entry["pending"] = False
                for flag in ("last_error", "attempts", "next_retry_at"):
                    entry.pop(flag, None)
                entry["section"] = self._section_name(STATUS_TO_SECTION_KEY["todo"])
                entry["reopen_ot_id"] = ot_id
                entry["reopen_source"] = "opentodo"
                entry["reopen_gen"] = int(entry.get("reopen_gen") or 0) + 1
                seen = [str(m) for m in (entry.get("seen") or [])]
                seen = [m for m in seen if m != "status:done"]
                if "status:todo" not in seen:
                    seen.append("status:todo")
                entry["seen"] = seen
                try:
                    rows = read_cards(self.db_path, task_id, include_archived=True)
                    if rows:
                        entry["hsnap"] = hermes_snapshot(rows[0], self.token)
                except Exception:  # noqa: BLE001 - keep existing snapshot
                    pass
                self.summary["reverse_reopened"] += 1
                self._log(
                    f"reverse: reopened Hermes card {key} from OpenTodo task {ot_id}"
                )
                changed = True
                self._save(state)
                continue
            safe_reason = excerpt(str(reason), 160, self.token)
            if not entry.get("ot_reopen_failed_logged"):
                entry["ot_reopen_failed_logged"] = now
                self._log(
                    f"reverse: cannot reopen {key} from OpenTodo yet "
                    f"({safe_reason}); will retry"
                )
            if not entry.get("ot_reopen_comment_at"):
                try:
                    kb, kbc = _load_hermes_kanban_api()
                    if kb is None or kbc is None:
                        self._warn_once(
                            state,
                            "ot_reopen_comment_failed",
                            f"reverse: reopen comment for {key} unavailable "
                            "(kanban API unavailable)",
                        )
                    else:
                        with kbc.connect_closing(db_path=self.db_path) as conn:
                            _SUPPRESS_TASK_HOOKS.add(task_id)
                            try:
                                kb.add_comment(
                                    conn,
                                    task_id,
                                    author="opentodo",
                                    body="Reopened in OpenTodo; reopen this card from the"
                                    " dashboard",
                                )
                            finally:
                                _SUPPRESS_TASK_HOOKS.discard(task_id)
                        entry["ot_reopen_comment_at"] = now
                except Exception as exc:  # noqa: BLE001 - never escape
                    self._warn_once(
                        state,
                        "ot_reopen_comment_failed",
                        f"reverse: reopen comment for {key} failed "
                        f"({excerpt(f'{type(exc).__name__}: {exc}', 120, self.token)})",
                    )
            self._defer_ot_pending(entry, "reopen", safe_reason)
            changed = True
            self._save(state)
        if changed:
            self._save(state)

    # ---- reconcile pass ----------------------------------------------------
    def _seed_legacy_snapshots(
        self, state: dict, cards: list[dict], board: str
    ) -> bool:
        tasks = state.get("tasks")
        if not isinstance(tasks, dict):
            return False
        changed = False
        for card in cards:
            entry = tasks.get(f"{board}:{card['id']}")
            if not isinstance(entry, dict):
                continue
            if isinstance(entry.get("hsnap"), dict) and isinstance(
                entry.get("snap"), dict
            ):
                continue
            if not entry.get("ot_id") or entry.get("completed"):
                continue
            if not isinstance(entry.get("hsnap"), dict):
                entry["hsnap"] = hermes_snapshot(card, self.token)
            if not isinstance(entry.get("snap"), dict):
                entry["snap"] = ot_snapshot(card, self.token, entry.get("assignee"))
            changed = True
        return changed

    def _prune_state(self, board: str, db_path: Path) -> int:
        try:
            cards = read_all_card_statuses(db_path)
        except Exception:
            return 0
        now = int(time.time())
        prefix = f"{board}:"
        archived_after = self._cfg_float("prune_archived_after_seconds", 604800)
        max_gone = max(0, int(self._cfg_float("max_gone_entries", 200)))
        gone_retention = self._cfg_float("gone_retention_seconds", 2592000)
        removed = 0

        def prune(state: dict) -> bool:
            nonlocal removed
            tasks = state.get("tasks")
            if not isinstance(tasks, dict):
                return True
            for key in list(tasks.keys()):
                entry = tasks.get(key)
                if not isinstance(entry, dict) or not str(key).startswith(prefix):
                    continue
                task_id = str(key)[len(prefix) :]
                status = cards.get(task_id)
                if status is None:
                    del tasks[key]
                    removed += 1
                    continue
                if status == "archived":
                    try:
                        synced = float(entry.get("synced_at") or 0)
                    except (TypeError, ValueError):
                        synced = 0.0
                    if now - synced > archived_after:
                        del tasks[key]
                        removed += 1
                        continue

            gone_keys = [
                key
                for key in tasks
                if str(key).startswith(prefix)
                and isinstance(tasks[key], dict)
                and tasks[key].get("gone")
            ]

            def gone_at(key: str) -> float:
                try:
                    return float(tasks[key].get("gone_at") or 0)
                except (TypeError, ValueError):
                    return 0.0

            gone_keys.sort(key=lambda k: (gone_at(k), k))
            if len(gone_keys) > max_gone:
                for key in gone_keys[: len(gone_keys) - max_gone]:
                    if key in tasks:
                        del tasks[key]
                        removed += 1
                gone_keys = gone_keys[len(gone_keys) - max_gone :] if max_gone else []
            for key in gone_keys:
                entry = tasks.get(key)
                if not isinstance(entry, dict):
                    continue
                stamp = gone_at(key)
                if stamp and now - stamp > gone_retention:
                    task_id = str(key)[len(prefix) :]
                    status = cards.get(task_id)
                    if not status or status == "archived":
                        del tasks[key]
                        removed += 1

            for key, entry in tasks.items():
                if not isinstance(entry, dict) or not str(key).startswith(prefix):
                    continue
                seen = entry.get("seen")
                if not isinstance(seen, list):
                    continue
                capped = _cap_seen_markers(seen)
                if capped != [str(m) for m in seen]:
                    removed += max(0, len(seen) - len(capped))
                    entry["seen"] = capped
            ot_bucket = state.get("ot_tasks")
            if isinstance(ot_bucket, dict):
                for ot_id in list(ot_bucket.keys()):
                    item = ot_bucket.get(ot_id)
                    if not isinstance(item, dict):
                        continue
                    try:
                        stamp = float(item.get("updated_at") or item.get("at") or 0)
                    except (TypeError, ValueError):
                        stamp = 0.0
                    if now - stamp > gone_retention:
                        del ot_bucket[ot_id]
                        removed += 1
            return True

        result = self.state_store.mutate(prune)
        if result is None:
            return 0
        return removed

    def reconcile(
        self,
        board: Optional[str] = None,
        task_id: Optional[str] = None,
        *,
        reverse: Optional[bool] = None,
    ) -> dict:
        board = (board or str(self.cfg.get("board") or "default")).strip() or "default"
        if not self.cfg.get("enabled", True):
            return self.summary
        missing_config = [
            k
            for k in ("mcp_url", "workspace")
            if not str(self.cfg.get(k) or "").strip()
        ]
        if missing_config:
            self._log_missing_config(missing_config)
            return self.summary
        if not self.token:
            self._log_no_token()
            return self.summary
        scoped = bool(task_id)
        if scoped:
            hook_budget = max(0.0, self._cfg_float("hook_budget_seconds", 3.0))
            cap = time.monotonic() + hook_budget
            if self.deadline > cap:
                self.deadline = cap
            client_deadline = getattr(self.client, "deadline", None)
            if client_deadline is not None and client_deadline > self.deadline:
                try:
                    self.client.deadline = self.deadline
                except Exception:
                    pass
        self.summary.pop("pruned", None)
        self._section_missing_seen.clear()
        self._bootstrap_failed_keys.clear()
        state = self.state_store.load_locked()
        if state is None:
            self.summary["skipped"] += 1
            return self.summary
        self._baseline = copy.deepcopy(state)
        self._changed_this_tick = False
        pacer = (state.get("meta") or {}).get("pacer")
        if (
            isinstance(pacer, dict)
            and float(pacer.get("cooldown_until") or 0) > time.time()
        ):
            return self.summary
        if self._migrate_v040_sections(state):
            self._save(state)
        if self._migrate_v041_sections(state):
            self._save(state)
        db_path = self.db_path or board_db_path(board, self.cfg)
        self.db_path = db_path
        if not db_path.exists():
            self.summary["errors"].append(f"kanban db not found: {db_path}")
            return self.summary
        try:
            project = self.resolve_project(state, self.client)
        except _StopTick:
            return self.summary
        except McpError as exc:
            if exc.auth:
                self._warn_auth(state, exc)
                return self.summary
            msg = excerpt(str(exc), 160, self.token)
            self.summary["errors"].append(msg)
            self._log(f"board={board} project resolution failed: {msg}")
            return self.summary
        warned_meta = state.setdefault("meta", {}).setdefault("warned", {})
        warned_meta.pop("missing_token", None)
        warned_meta.pop("missing_config", None)
        stopped = False
        if not scoped and not self._bootstrap_done(state):
            try:
                self._bootstrap(state, project, board, db_path)
            except _StopTick:
                stopped = True
            except McpError as exc:
                if exc.auth:
                    self._warn_auth(state, exc)
                else:
                    msg = excerpt(f"bootstrap: {exc}", 160, self.token)
                    self.summary["errors"].append(msg)
                    self._log(f"board={board} bootstrap failed: {msg}")
                stopped = True
            except Exception as exc:  # noqa: BLE001
                msg = excerpt(
                    f"bootstrap: {type(exc).__name__}: {exc}", 160, self.token
                )
                self.summary["errors"].append(msg)
                self._log(f"board={board} bootstrap failed: {msg}")
                stopped = True
        reverse_enabled = (
            bool(self.cfg.get("reverse_sync", True))
            if reverse is None
            else bool(reverse)
        )
        if (
            not scoped
            and not stopped
            and reverse_enabled
            and self._bootstrap_done(state)
            and self._budget_left() > 0.3
        ):
            try:
                self.ot_to_hermes_pass(state, project, board)
            except _StopTick:
                stopped = True
            except McpError as exc:
                if exc.auth:
                    self._warn_auth(state, exc)
                else:
                    msg = excerpt(f"ot->hermes: {exc}", 160, self.token)
                    self.summary["errors"].append(msg)
                    self._log(f"board={board} ot->hermes failed: {msg}")
                stopped = True
            except Exception as exc:  # noqa: BLE001
                msg = excerpt(
                    f"ot->hermes: {type(exc).__name__}: {exc}", 160, self.token
                )
                self.summary["errors"].append(msg)
                self._log(f"board={board} ot->hermes failed: {msg}")
                stopped = True
        cards = [] if stopped else read_cards(db_path, task_id)
        if cards and self._seed_legacy_snapshots(state, cards, board):
            self._save(state)
        max_cards = max(1, int(self.cfg.get("max_tasks_per_tick") or 25))
        now = time.time()
        pending_cards = []
        for card in cards:
            key = f"{board}:{card['id']}"
            if key in self._bootstrap_failed_keys:
                continue
            entry = state.get("tasks", {}).get(key)
            if isinstance(entry, dict):
                try:
                    if float(entry.get("next_retry_at") or 0) > now:
                        continue
                except (TypeError, ValueError):
                    pass
            section_key = STATUS_TO_SECTION_KEY.get(
                str(card.get("status") or ""), "todo"
            )
            needs = self._card_needs_sync(entry, card, section_key)
            if (
                not needs
                and isinstance(entry, dict)
                and entry.get("ot_id")
                and not entry.get("gone")
                and not entry.get("completed")
                and entry.get("section") not in (project.get("sections") or {})
            ):
                needs = True
            if needs:
                pending_cards.append(card)
            else:
                self.summary["skipped"] += 1

        def _due_sort_key(card: dict) -> tuple[float, float]:
            entry = state.get("tasks", {}).get(f"{board}:{card['id']}")
            try:
                retry_at = (
                    float(entry.get("next_retry_at") or 0)
                    if isinstance(entry, dict)
                    else 0.0
                )
            except (TypeError, ValueError):
                retry_at = 0.0
            try:
                created = float(card.get("created_at") or 0)
            except (TypeError, ValueError):
                created = 0.0
            return (retry_at, created)

        pending_cards.sort(key=_due_sort_key)
        pending_cards = pending_cards[:max_cards]
        adopt_index: dict = {}
        if pending_cards and any(
            not (state.get("tasks", {}).get(f"{board}:{c['id']}") or {}).get("ot_id")
            for c in pending_cards
        ):
            try:
                adopt_index = self._adopt_index(self.client, project["id"], state)
            except _StopTick:
                return self.summary
            except McpError as exc:
                if exc.auth:
                    self._warn_auth(state, exc)
                    return self.summary
                msg = excerpt(f"adopt list_tasks: {exc}", 160, self.token)
                self.summary["errors"].append(msg)
                self._log(f"board={board} adoption failed: {msg}")
                return self.summary
        if pending_cards:
            try:
                self._sync_cards(state, project, adopt_index, pending_cards, board)
            except _StopTick:
                stopped = True
            except McpError as exc:
                if exc.auth:
                    self._warn_auth(state, exc)
                else:
                    self.summary["errors"].append(excerpt(str(exc), 160, self.token))
                stopped = True
        if (
            not scoped
            and not stopped
            and reverse_enabled
            and self._bootstrap_done(state)
            and self._budget_left() > 0.3
        ):
            try:
                self.reverse_pass(state, project, board, enabled=reverse_enabled)
            except _StopTick:
                stopped = True
            except McpError as exc:
                if exc.auth:
                    self._warn_auth(state, exc)
                else:
                    self.summary["errors"].append(
                        excerpt(f"reverse: {exc}", 160, self.token)
                    )
                stopped = True
            except Exception as exc:  # noqa: BLE001
                self.summary["errors"].append(
                    excerpt(f"reverse: {type(exc).__name__}: {exc}", 160, self.token)
                )
                stopped = True
            if not stopped and (state.get("meta") or {}).get("reverse_dirty"):
                state["meta"].pop("reverse_dirty", None)
        self._save(state)
        if not scoped and not stopped:
            pruned = self._prune_state(board, db_path)
            if pruned > 0:
                self.summary["pruned"] = pruned
                self._changed_this_tick = True
        if self._changed_this_tick:
            stamp = int(time.time())

            def touch(latest: dict) -> bool:
                latest.setdefault("meta", {})["last_run"] = stamp
                return True

            self.state_store.mutate(touch)
        activity = any(
            self.summary[k]
            for k in (
                "created",
                "updated",
                "moved",
                "commented",
                "completed",
                "pending",
                "gone",
                "reverse_completed",
                "reverse_pending",
                "ot_created",
                "ot_updated",
                "ot_commented",
                "conflicts",
                "reverse_reopened",
                "ot_untick_ignored",
                "section_noop",
            )
        ) or bool(self.summary.get("pruned"))
        if not stopped and activity:
            pruned_note = (
                f" pruned={self.summary['pruned']}"
                if self.summary.get("pruned")
                else ""
            )
            updated_note = (
                f" updated={self.summary['updated']}"
                if self.summary.get("updated")
                else ""
            )
            extra_notes = ""
            for note_key in (
                "ot_created",
                "ot_updated",
                "ot_commented",
                "conflicts",
                "reverse_reopened",
                "ot_untick_ignored",
                "section_noop",
            ):
                if self.summary.get(note_key):
                    extra_notes += f" {note_key}={self.summary[note_key]}"
            self._log(
                f"board={board} created={self.summary['created']}{updated_note} "
                f"moved={self.summary['moved']} "
                f"commented={self.summary['commented']} completed={self.summary['completed']} "
                f"reverse_completed={self.summary['reverse_completed']} "
                f"reverse_pending={self.summary['reverse_pending']} "
                f"gone={self.summary['gone']} "
                f"pending={self.summary['pending']} errors={self.summary['errors']}"
                f"{pruned_note}{extra_notes}"
            )
        return self.summary

    def _log_missing_config(self, missing: list[str]) -> None:
        signature = ",".join(missing)
        seen_key = f"missing_config:{signature}"
        if seen_key in self._warned_logged:
            return
        self._warned_logged.add(seen_key)
        flagged = False

        def mark(state: dict) -> bool:
            warned = state.setdefault("meta", {}).setdefault("warned", {})
            if warned.get("missing_config") != signature:
                warned["missing_config"] = signature
                return True
            return False

        try:
            result = self.state_store.mutate(mark)
            if result is None:
                flagged = True
            else:
                flagged = bool(result)
        except Exception:
            flagged = True
        if flagged:
            fixes = "; ".join(
                f"hermes config set plugins.entries.{PLUGIN_NAME}.settings.{k} <value>"
                for k in missing
            )
            self._log(
                f"config incomplete: missing {', '.join(missing)}; "
                f"mirror paused (no-op). Fix: {fixes}"
            )

    def _log_no_token(self) -> None:
        if "missing_token" in self._warned_logged:
            return
        self._warned_logged.add("missing_token")
        flagged = False

        def mark(state: dict) -> bool:
            warned = state.setdefault("meta", {}).setdefault("warned", {})
            if not warned.get("missing_token"):
                warned["missing_token"] = int(time.time())
                return True
            return False

        try:
            result = self.state_store.mutate(mark)
            if result is None:
                flagged = True
            else:
                flagged = bool(result)
        except Exception:
            flagged = True
        if flagged:
            self._log(
                f"token env {self.cfg.get('token_env')} is missing; mirror paused (no-op)"
            )

    def _warn_auth(self, state: dict, exc: McpError) -> None:
        first = not (state.get("meta", {}).get("warned") or {}).get("auth_failed")
        detail = excerpt(str(exc), 200, self.token)
        self._warn_once(
            state,
            "auth_failed",
            f"OpenTodo MCP rejected the token ({detail}); mirror paused (no-op)",
        )
        if first:
            self._save(state)


# --------------------------------------------------------------------------
# hook entry points (never raise into Hermes)
# --------------------------------------------------------------------------
def _safe_run(
    board: Optional[str] = None, task_id: Optional[str] = None
) -> Optional[dict]:
    try:
        cfg = normalize_config(_CTX_CONFIG or load_defaults())
        if not cfg.get("enabled", True):
            return None
        engine = SyncEngine(cfg)
        return engine.reconcile(board=board, task_id=task_id)
    except McpError as exc:
        try:
            cfg = normalize_config(_CTX_CONFIG or load_defaults())
            log_line(
                cfg,
                excerpt(f"sync hook skipped: {exc}", 300, read_token(cfg)),
            )
        except Exception:
            pass
    except Exception as exc:  # noqa: BLE001
        try:
            cfg = normalize_config(_CTX_CONFIG or load_defaults())
            log_line(
                cfg,
                excerpt(
                    f"sync hook error: {type(exc).__name__}: {exc}",
                    300,
                    read_token(cfg),
                ),
            )
        except Exception:
            pass
    return None


_CTX_CONFIG: Optional[dict] = None
# Task ids whose lifecycle hooks are being fired by the plugin's own reverse
# completion; the hook handler must not re-enter reconcile for them.
_SUPPRESS_TASK_HOOKS: set = set()


def _mark_reverse_dirty() -> None:
    try:
        cfg = normalize_config(_CTX_CONFIG or load_defaults())
        store = StateStore(state_path_for(cfg))

        def mark(state: dict) -> bool:
            state.setdefault("meta", {})["reverse_dirty"] = True
            return True

        store.mutate(mark)
    except Exception:
        pass


def handle_dispatch_tick(**kwargs: Any) -> None:
    try:
        _safe_run(board=kwargs.get("board") or None)
    except Exception:  # noqa: BLE001
        pass


def _handle_task_hook(kind: str, *, mark_dirty: bool = False, **kwargs: Any) -> None:
    try:
        task_id = kwargs.get("task_id")
        if not task_id or str(task_id) in _SUPPRESS_TASK_HOOKS:
            return
        if mark_dirty:
            _mark_reverse_dirty()
        _safe_run(board=kwargs.get("board") or None, task_id=str(task_id))
    except Exception:  # noqa: BLE001
        pass


def handle_claimed(**kwargs: Any) -> None:
    _handle_task_hook("claimed", **kwargs)


def handle_completed(**kwargs: Any) -> None:
    _handle_task_hook("completed", mark_dirty=True, **kwargs)


def handle_blocked(**kwargs: Any) -> None:
    _handle_task_hook("blocked", mark_dirty=True, **kwargs)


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
        print(
            json.dumps(
                {
                    "state_file": str(state_path_for(cfg)),
                    "token_present": bool(read_token(cfg)),
                    "project": state.get("project", {}).get("id"),
                    "tracked_tasks": len(tasks),
                    "pending": [k for k, v in tasks.items() if v.get("pending")],
                    "last_run": (state.get("meta") or {}).get("last_run"),
                },
                indent=1,
            )
        )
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
