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

from iris_state import (
    IRIS_MAX_CHARS,
    MEMORY_MAX_CHARS,
    REPO_ROOT,
    SEPARATOR,
    USER_MAX_CHARS,
    configured_workspace,
    is_due,
    parse_candidates,
    parse_followups,
    read_text,
    split_entries,
    trim,
)

DEFAULT_QUIET_HOURS = "23:00-07:00"
DEFAULT_IRIS_TEMPLATE = REPO_ROOT / "templates" / "IRIS.md"
QUIET_HOURS_PATTERN = re.compile(r"((?:[01][0-9]|2[0-3]):[0-5][0-9])-((?:[01][0-9]|2[0-3]):[0-5][0-9])")


def body(text: str, marker: str) -> str:
    return text.partition(marker)[2] if marker in text else text


def memory_status(file: Path, max_chars: int) -> dict[str, int]:
    entries = split_entries(body(read_text(file), "<!-- ENTRIES -->"))
    used = len(SEPARATOR.join(entries))
    return {
        "entries": len(entries),
        "used_chars": used,
        "max_chars": max_chars,
        "usage_percent": (200 * used + max_chars) // (2 * max_chars),
    }


def pending_candidates(file: Path) -> int:
    return len(parse_candidates(read_text(file))[1])


def due_followups(file: Path, now_local: str) -> list[dict[str, str]]:
    now_minute = now_local[:16].replace("T", " ")
    return [record for record in parse_followups(read_text(file))[1] if is_due(record, now_minute)]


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
    # 集計モジュールは preflight だけが使うため、依存はここに閉じる。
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
    return configured_workspace() or REPO_ROOT / "workspace"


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
            and not configured_workspace()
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
