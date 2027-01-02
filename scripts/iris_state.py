"""State under workspace/ shared by memory_cli.py, followup_cli.py and heartbeat_preflight.py.

Formats, limits and validation mirror .pi/extensions/personal-agent/core.mjs
(tests/test_memory_cli.py and tests/test_followup_cli.py check both implementations against each other).
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

IRIS_MAX_CHARS = 1000
USER_MAX_CHARS = 1500
MEMORY_MAX_CHARS = 2500
CANDIDATE_MAX_CHARS = 2000
CANDIDATE_SOURCE_MAX_CHARS = 200
MAX_CANDIDATES = 50
SEPARATOR = "\n§\n"
REPO_ROOT = Path(__file__).resolve().parents[1]
CANDIDATES_MARKER = "<!-- CANDIDATES -->"
FOLLOWUPS_MARKER = "<!-- FOLLOWUPS_JSONL -->"
LOCK_FILE = ".iris-state.lock"
LOCK_TIMEOUT_SECONDS = 10.0
# ECMAScript String.trim() whitespace, not Python's broader str.strip() default.
JS_WHITESPACE = "\t\n\v\f\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
DUE_PATTERN = re.compile(r"([0-9]{4})-([0-9]{2})-([0-9]{2})(?: ([0-9]{2}):([0-9]{2}))?")
CANDIDATE_ID = re.compile(r"cand-[0-9a-f]{4,6}")
FOLLOWUP_ID = re.compile(r"fu-(?:[0-9]{1,6}|[0-9a-f]{6})")
INVALID_ENTRY_PATTERN = re.compile(r"(?:^|\n)§(?:\n|$)|[\ud800-\udfff]")
IRIS_REASON = "workspace/IRIS.md is human-owned and read-only for the agent. Propose edits in chat instead of modifying it directly."

if os.name == "nt":
    import msvcrt

    def _try_lock(fd: int) -> bool:
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except PermissionError:
            return False
        return True

    def _unlock(fd: int) -> None:
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)

else:
    import fcntl

    def _try_lock(fd: int) -> bool:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True

    def _unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)


class WorkspaceError(Exception):
    """The workspace is missing or is not an allowed place to keep state."""


def trim(text: str) -> str:
    return text.strip(JS_WHITESPACE)


def normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def clean_entry(text: str) -> str:
    return trim(normalize_newlines(text))


def valid_entry(entry: str) -> bool:
    return bool(entry) and not INVALID_ENTRY_PATTERN.search(entry)


def valid_due(due: object) -> bool:
    match = DUE_PATTERN.fullmatch(due) if isinstance(due, str) else None
    if not match:
        return False
    try:
        # Range checks like the extension's: newer fromisoformat() versions also accept 24:00.
        datetime(*(int(part or 0) for part in match.groups()))
    except ValueError:
        return False
    return True


def read_text(path: Path) -> str:
    try:
        return normalize_newlines(path.read_bytes().decode("utf-8"))
    except FileNotFoundError:
        return ""


def atomic_write(path: Path, text: str) -> None:
    data = text.encode("utf-8")
    fd, temporary = tempfile.mkstemp(prefix=".personal-agent-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def json_stringify(value: object) -> str:
    """Serialize like JSON.stringify: compact, unescaped Unicode, escaped lone surrogates."""
    encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    # Escaping lone surrogates keeps the file valid UTF-8.
    return re.sub(r"[\ud800-\udfff]", lambda found: f"\\u{ord(found[0]):04x}", encoded)


def split_document(text: str, marker: str, heading: str) -> tuple[str, str]:
    index = text.find(marker)
    if index < 0:
        return f"# {heading}\n\n{marker}", text
    end = index + len(marker)
    return text[:end], text[end:]


def split_entries(body: str) -> list[str]:
    return [entry for part in body.split(SEPARATOR) if (entry := trim(part))]


def reject_constant(value: str) -> None:
    raise ValueError(f"Invalid JSON constant in a record: {value}")


def load_record(text: str) -> object:
    """Parse one ledger line like JSON.parse: no NaN/Infinity, and no size limit on (unused) integers.

    How deeply Python's json can nest differs by version and platform; JSON.parse has no such limit.
    Where Python gives up, the line is rejected like any broken record, leaving the ledger untouched.
    """
    try:
        return json.loads(text, parse_int=float, parse_constant=reject_constant)
    except RecursionError:
        raise ValueError("A record is nested too deeply.") from None


def parse_candidates(text: str) -> tuple[str, list[dict]]:
    header, body = split_document(text, CANDIDATES_MARKER, "Memory Candidates")
    records: list[dict] = []
    seen: set[str] = set()
    for line in trim(body).split("\n"):
        if not trim(line):
            continue
        match = re.fullmatch(r"- \[([^\]]+)\] (.+)", trim(line), re.DOTALL)
        if not match or not CANDIDATE_ID.fullmatch(match[1]):
            raise ValueError("Invalid candidate record.")
        data = load_record(match[2])
        if not isinstance(data, dict):
            raise ValueError("Invalid candidate record.")
        target, source, created, content = (data.get(key) for key in ("target", "source", "created", "content"))
        if (
            target not in ("user", "memory")
            or not isinstance(source, str) or len(source) > CANDIDATE_SOURCE_MAX_CHARS
            or not isinstance(created, str) or len(created) != 16 or created[10] != "T"
            or not valid_due(created.replace("T", " "))
            or not isinstance(content, str) or not valid_entry(content) or len(content) > CANDIDATE_MAX_CHARS
            or match[1] in seen
        ):
            raise ValueError("Invalid candidate record.")
        seen.add(match[1])
        records.append({"id": match[1], "target": target, "source": source, "created": created, "content": content})
    if len(records) > MAX_CANDIDATES:
        raise ValueError("Too many candidate records.")
    return header, records


def parse_followups(text: str) -> tuple[str, list[dict[str, str]]]:
    header, body = split_document(text, FOLLOWUPS_MARKER, "Follow-ups")
    lines = trim(body).split("\n") if trim(body) else []
    if lines and (len(lines) < 2 or lines[0] != "```jsonl" or lines[-1] != "```"):
        raise ValueError("Invalid follow-up ledger fence.")
    records: list[dict[str, str]] = []
    seen: set[str] = set()
    for line in lines[1:-1]:
        if not trim(line):
            continue
        data = load_record(line)
        if not isinstance(data, dict):
            raise ValueError("Invalid follow-up record.")
        record = {key: data.get(key, "" if key in ("thread_link", "note") else None)
                  for key in ("id", "status", "due", "title", "thread_link", "note")}
        if (
            any(not isinstance(value, str) for value in record.values())
            or not FOLLOWUP_ID.fullmatch(record["id"])
            or record["id"] in seen or record["status"] not in ("open", "done", "cancelled")
            or not valid_due(record["due"]) or not trim(record["title"])
        ):
            raise ValueError("Invalid follow-up record.")
        seen.add(record["id"])
        records.append(record)
    return header, records


def is_due(record: dict[str, str], now_minute: str) -> bool:
    """now_minute is local "YYYY-MM-DD HH:MM"; a date without a time is due from 00:00."""
    return record["status"] == "open" and record["due"] <= now_minute


def configured_workspace() -> Path | None:
    """IRIS_WORKSPACE_DIR, if set, read like the extension: String.trim(), then path.resolve (which
    collapses ".." before any link is followed)."""
    configured = trim(os.environ.get("IRIS_WORKSPACE_DIR", ""))
    return Path(os.path.abspath(configured)).resolve() if configured else None


def resolve_workspace(override: str | None, required: str, repo_root: Path = REPO_ROOT) -> Path:
    """Allow only <repository>/workspace, IRIS_WORKSPACE_DIR, or a --workspace below the temporary directory."""
    if override is None:
        # The workspace root itself may be a symlink or junction (see README); nothing below it may be.
        root = configured_workspace() or (repo_root / "workspace").resolve()
    else:
        if not override.strip():
            raise WorkspaceError("--workspace must not be empty.")
        root = Path(override).resolve()
        # samefile, not a string prefix: a case-insensitive file system spells one directory in many ways.
        checkout = next((part for part in (root, *root.parents) if part.exists() and os.path.samefile(part, repo_root)), None)
        # A command line must not be able to aim a write at an arbitrary tree. The second test covers
        # a checkout that itself sits below the temporary directory.
        if Path(tempfile.gettempdir()).resolve() not in root.parents or (
            checkout is not None and root.relative_to(checkout).parts[:1] != (".tmp",)
        ):
            raise WorkspaceError(
                f"Refusing --workspace outside the system temporary directory (it is for tests only): {root}. "
                "Set IRIS_WORKSPACE_DIR to use another site workspace."
            )
    # Never create directories: an empty linked worktree must not silently grow a second state tree.
    if not (root / required).is_dir():
        raise WorkspaceError(
            f"{required.capitalize()} directory not found: {root / required}. Run scripts/bootstrap_workspace.py "
            "on the root checkout, or point IRIS_WORKSPACE_DIR at it."
        )
    return root


def guarded_path(root: Path, *parts: str) -> Path:
    """Return root/parts..., refusing links that would lead elsewhere (including to IRIS.md)."""
    path = root
    for name in parts:
        path = path / name
        if os.path.islink(path) or os.path.normcase(os.path.realpath(path)) != os.path.normcase(path):
            raise ValueError(f"Refusing to follow a symbolic link or junction: {path}")
    # The persona may itself be a link; never write the file it reads from. A link to a file that does not
    # exist yet is matched by directory identity (realpath may leave junctions or another spelling in it)
    # and by case-folded name, like the extension's pathKey.
    iris = root / "IRIS.md"
    linked = Path(os.path.realpath(iris))
    if (
        linked.name.casefold() == path.name.casefold() and linked.parent.is_dir() and path.parent.is_dir()
        and os.path.samefile(linked.parent, path.parent)
    ) or (iris.exists() and path.exists() and os.path.samefile(iris, path)):
        raise ValueError(IRIS_REASON)
    return path


@contextmanager
def state_lock(root: Path, timeout: float | None = None) -> Iterator[None]:
    """Hold the workspace's inter-process write lock for one read-modify-write (not re-entrant).

    The OS drops the lock when its process exits, so the empty lock file never goes stale and is never
    deleted. It serializes the Python CLIs only: the Pi extension does not take it, and a Windows process
    and a WSL process sharing one directory do not see each other's locks.
    """
    path = guarded_path(root, LOCK_FILE)
    deadline = time.monotonic() + (LOCK_TIMEOUT_SECONDS if timeout is None else timeout)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        while not _try_lock(fd):
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"Timed out waiting for another writer to release {path}. Nothing was changed; retry."
                )
            time.sleep(0.05)
        try:
            yield
        finally:
            _unlock(fd)
    finally:
        os.close(fd)
