#!/usr/bin/env python3
"""Report the local personal-agent state without changing the workspace."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path

IRIS_MAX_CHARS = 1000
USER_MAX_CHARS = 1500
MEMORY_MAX_CHARS = 2500
CANDIDATE_MAX_CHARS = 2000
CANDIDATE_SOURCE_MAX_CHARS = 200
MAX_CANDIDATES = 50
DEFAULT_QUIET_HOURS = "23:00-07:00"
SEPARATOR = "\n§\n"
REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_IRIS_TEMPLATE = REPO_ROOT / "templates" / "IRIS.md"
# ECMAScript String.trim() whitespace, not Python's broader str.strip() default.
JS_WHITESPACE = "\t\n\v\f\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
DUE_PATTERN = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}(?: [0-9]{2}:[0-9]{2})?")
QUIET_HOURS_PATTERN = re.compile(r"((?:[01][0-9]|2[0-3]):[0-5][0-9])-((?:[01][0-9]|2[0-3]):[0-5][0-9])")


def trim(text: str) -> str:
    return text.strip(JS_WHITESPACE)


def read_text(file: Path) -> str:
    try:
        return file.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


def body(text: str, marker: str) -> str:
    return text.partition(marker)[2] if marker in text else text


def memory_status(file: Path, max_chars: int) -> dict[str, int]:
    entries = [entry for part in body(read_text(file), "<!-- ENTRIES -->").split(SEPARATOR) if (entry := trim(part))]
    used = len(SEPARATOR.join(entries))
    return {
        "entries": len(entries),
        "used_chars": used,
        "max_chars": max_chars,
        "usage_percent": (200 * used + max_chars) // (2 * max_chars),
    }


def valid_due(due: object) -> bool:
    if not isinstance(due, str) or not DUE_PATTERN.fullmatch(due):
        return False
    try:
        datetime.fromisoformat(due)
    except ValueError:
        return False
    return True


def pending_candidates(file: Path) -> int:
    seen: set[str] = set()
    for line in body(read_text(file), "<!-- CANDIDATES -->").split("\n"):
        if not trim(line):
            continue
        match = re.fullmatch(r"- \[(cand-[0-9a-f]{4,6})\] (.+)", trim(line))
        if not match or match[1] in seen:
            raise ValueError("Invalid candidate record.")
        record = json.loads(match[2])
        created = record.get("created")
        content = record.get("content")
        source = record.get("source")
        if (
            record.get("target") not in ("user", "memory")
            or not isinstance(source, str) or len(source) > CANDIDATE_SOURCE_MAX_CHARS
            or not isinstance(created, str) or len(created) != 16 or created[10] != "T"
            or not valid_due(created.replace("T", " "))
            or not isinstance(content, str) or not content or len(content) > CANDIDATE_MAX_CHARS
            or re.search(r"(?:^|\n)§(?:\n|$)|[\ud800-\udfff]", content)
        ):
            raise ValueError("Invalid candidate record.")
        seen.add(match[1])
    if len(seen) > MAX_CANDIDATES:
        raise ValueError("Too many candidate records.")
    return len(seen)


def due_followups(file: Path, now_local: str) -> list[dict[str, str]]:
    text = trim(body(read_text(file), "<!-- FOLLOWUPS_JSONL -->"))
    if not text:
        return []
    lines = text.split("\n")
    if len(lines) < 2 or lines[0] != "```jsonl" or lines[-1] != "```":
        raise ValueError("Invalid follow-up ledger fence.")
    seen: set[str] = set()
    result = []
    now_minute = now_local[:16].replace("T", " ")
    for line in lines[1:-1]:
        if not trim(line):
            continue
        record = json.loads(line)
        item = {key: record.get(key, "" if key in ("thread_link", "note") else None)
                for key in ("id", "status", "due", "title", "thread_link", "note")}
        if (
            any(not isinstance(value, str) for value in item.values())
            or not re.fullmatch(r"fu-(?:[0-9]{1,6}|[0-9a-f]{6})", item["id"])
            or item["id"] in seen or item["status"] not in ("open", "done", "cancelled")
            or not valid_due(item["due"]) or not trim(item["title"])
        ):
            raise ValueError("Invalid follow-up record.")
        seen.add(item["id"])
        if item["status"] == "open" and item["due"] <= now_minute:
            result.append(item)
    return result


def heartbeat_state(file: Path) -> dict:
    raw = read_text(file)
    state = json.loads(raw) if trim(raw) else {}
    if not isinstance(state, dict) or not isinstance(state.get("runs", {}), dict):
        raise ValueError("Invalid heartbeat state.")
    return {"runs": state.get("runs", {})}


def read_optional_text(file: Path) -> tuple[bool, str]:
    try:
        return True, file.read_text(encoding="utf-8")
    except FileNotFoundError:
        return False, ""


def iris_status(workspace: Path, template_file: Path | None = DEFAULT_IRIS_TEMPLATE) -> dict[str, object]:
    exists, raw = read_optional_text(workspace / "IRIS.md")
    source = "none"
    if exists:
        source = "workspace"
    elif template_file is not None:
        t_exists, t_raw = read_optional_text(template_file)
        if t_exists:
            source = "template"
            raw = t_raw
    text = trim(body(raw, "<!-- CONTENT -->"))
    used = len(text)
    return {
        "source": source,
        "used_chars": used,
        "max_chars": IRIS_MAX_CHARS,
        "usage_percent": (200 * used + IRIS_MAX_CHARS) // (2 * IRIS_MAX_CHARS),
    }


def preflight(
    workspace: Path,
    now: datetime,
    quiet_hours: str = DEFAULT_QUIET_HOURS,
    template_file: Path | None = DEFAULT_IRIS_TEMPLATE,
) -> dict:
    # memory_cli は本モジュールの定数だけを使うため、集計モジュールへの依存はここに閉じる。
    from friction_snapshot import read_workspace as read_friction_workspace

    match = QUIET_HOURS_PATTERN.fullmatch(quiet_hours)
    if not match:
        raise ValueError("Quiet hours must use HH:MM-HH:MM.")
    now_local = now.isoformat(timespec="seconds")[:19]
    time = now_local[11:16]
    start, end = match.groups()
    quiet = start <= time < end if start <= end else time >= start or time < end
    state = heartbeat_state(workspace / "ops" / "heartbeat-state.json")
    morning = state["runs"].get("morning")
    morning_date = morning.get("date") if isinstance(morning, dict) else None
    result = {
        "now_local": now_local,
        "quiet_hours": quiet,
        "morning_catchup_needed": now.hour >= 9 and morning_date != now_local[:10],
        "iris": iris_status(workspace, template_file),
        "memory": {
            "user": memory_status(workspace / "memory" / "USER.md", USER_MAX_CHARS),
            "memory": memory_status(workspace / "memory" / "MEMORY.md", MEMORY_MAX_CHARS),
        },
        "pending_candidates": pending_candidates(workspace / "memory" / "candidates.md"),
        "due_followups": due_followups(workspace / "ops" / "followups.md", now_local),
        "heartbeat_state": state,
    }
    friction = read_friction_workspace(workspace, now)
    if friction is not None:
        result["friction"] = friction
    return result


def is_git_worktree(repo_root: Path = REPO_ROOT) -> bool:
    git_marker = repo_root / ".git"
    try:
        return git_marker.is_file() and git_marker.read_text(encoding="utf-8", errors="ignore").lstrip().startswith("gitdir:")
    except OSError:
        return False


def resolve_default_workspace() -> Path:
    env_dir = os.environ.get("IRIS_WORKSPACE_DIR", "").strip()
    if env_dir:
        return Path(env_dir).resolve()
    return REPO_ROOT / "workspace"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, default=resolve_default_workspace())
    parser.add_argument("--template-iris", default=None, help="Optional fallback IRIS.md template path (empty string disables fallback)")
    parser.add_argument("--now", help="ISO8601 time (without an offset, treated as local time)")
    parser.add_argument("--quiet-hours", default=DEFAULT_QUIET_HOURS, metavar="HH:MM-HH:MM")
    parser.add_argument(
        "--require-workspace",
        action="store_true",
        help="Fail with exit code 3 if the workspace directory is missing or an empty linked-worktree directory",
    )
    args = parser.parse_args(argv)
    if args.require_workspace:
        workspace_abs = Path(os.path.abspath(args.workspace))
        in_worktree = is_git_worktree(workspace_abs.parent)
        workspace_missing = not args.workspace.is_dir()
        empty_worktree_workspace = (
            not workspace_missing
            and in_worktree
            and not os.environ.get("IRIS_WORKSPACE_DIR", "").strip()
            and not any((args.workspace / marker).exists() for marker in ("IRIS.md", "memory", "ops"))
        )
        if workspace_missing or empty_worktree_workspace:
            if in_worktree:
                print(
                    f"Workspace directory not found in linked git worktree: {workspace_abs}. "
                    "Bind the scheduled heartbeat to a root-checkout thread (bindToCurrentThread: true, freshSession: true) "
                    "or, only if the task is unbound, set its Workspace to 'Use the project checkout' in T3 Settings.",
                    file=sys.stderr,
                )
            else:
                print(
                    f"Workspace directory not found: {workspace_abs}. "
                    "Run scripts/bootstrap_workspace.py on the root checkout before running heartbeat.",
                    file=sys.stderr,
                )
            return 3
    try:
        now = datetime.now().astimezone()
        if args.now is not None:
            text = args.now[:-1] + "+00:00" if args.now.endswith("Z") else args.now
            now = datetime.fromisoformat(text)
            if now.tzinfo is not None:
                now = now.astimezone()
        if args.template_iris is None:
            template_file: Path | None = DEFAULT_IRIS_TEMPLATE
        elif args.template_iris == "":
            template_file = None
        else:
            template_file = Path(args.template_iris)
        report = preflight(args.workspace, now, args.quiet_hours, template_file=template_file)
    except (ValueError, TypeError, AttributeError, OSError) as exc:
        parser.error(str(exc))
    # Escaped output works even where the process locale is not UTF-8.
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
