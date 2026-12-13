#!/usr/bin/env python3
"""Check for or safely apply upstream t3-iris updates without touching site-local workspace data."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

REMOTE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
DEFAULT_GIT_TIMEOUT_SECONDS = 20


def validate_remote_name(remote: str) -> str:
    if not isinstance(remote, str) or not REMOTE_NAME_RE.fullmatch(remote):
        raise ValueError(f"Invalid git remote name: {remote!r}")
    return remote


def _git_env() -> dict[str, str]:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env.setdefault("GIT_SSH_COMMAND", "ssh -o BatchMode=yes")
    return env


def _run_git(
    repo_root: Path, *args: str, timeout: int = DEFAULT_GIT_TIMEOUT_SECONDS
) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=repo_root,
            env=_git_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired:
        return -1, "", f"git {args[0] if args else ''} timed out after {timeout}s"
    except OSError as exc:
        return -1, "", str(exc)


def _has_commits(repo_root: Path) -> bool:
    rc, _, _ = _run_git(repo_root, "rev-parse", "--verify", "HEAD")
    return rc == 0


def _current_branch(repo_root: Path) -> str:
    rc, stdout, _ = _run_git(repo_root, "rev-parse", "--abbrev-ref", "HEAD")
    return stdout.strip() if rc == 0 else ""


def _resolve_upstream(repo_root: Path, remote: str, branch: str) -> str:
    rc, stdout, _ = _run_git(repo_root, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    if rc == 0 and stdout.strip():
        candidate = stdout.strip()
        if candidate.startswith(f"{remote}/"):
            return candidate
    return f"{remote}/{branch}" if branch else f"{remote}/main"


def check_upstream(repo_root: Path, remote: str = "origin", fetch: bool = True) -> dict:
    validate_remote_name(remote)
    if not _has_commits(repo_root):
        return {"status": "no_commits", "branch": "", "ahead": 0, "behind": 0}
    branch = _current_branch(repo_root)
    if not branch or branch == "HEAD":
        return {"status": "detached_head", "branch": branch, "ahead": 0, "behind": 0}
    if fetch:
        rc, _, stderr = _run_git(repo_root, "fetch", "--quiet", "--", remote)
        if rc != 0:
            return {
                "status": "offline_or_error",
                "branch": branch,
                "remote": remote,
                "ahead": 0,
                "behind": 0,
                "detail": stderr.strip()[:200],
            }
    upstream = _resolve_upstream(repo_root, remote, branch)
    rc, stdout, stderr = _run_git(repo_root, "rev-list", "--left-right", "--count", f"HEAD...{upstream}")
    if rc != 0:
        return {
            "status": "no_upstream",
            "branch": branch,
            "upstream": upstream,
            "ahead": 0,
            "behind": 0,
            "detail": stderr.strip()[:200],
        }
    parts = stdout.strip().split()
    ahead = int(parts[0]) if len(parts) == 2 else 0
    behind = int(parts[1]) if len(parts) == 2 else 0
    return {
        "status": "update_available" if behind > 0 else "up_to_date",
        "branch": branch,
        "upstream": upstream,
        "ahead": ahead,
        "behind": behind,
    }


def _run_bootstrap_subprocess(repo_root: Path, workspace_override: Path | None) -> tuple[bool, list[str], str]:
    bootstrap_script = repo_root / "scripts" / "bootstrap_workspace.py"
    if not bootstrap_script.is_file():
        return True, [], ""
    cmd = [sys.executable, str(bootstrap_script)]
    if workspace_override is not None:
        cmd.extend(["--workspace", str(workspace_override.resolve())])
    try:
        proc = subprocess.run(
            cmd,
            cwd=repo_root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=DEFAULT_GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return False, [], str(exc)
    if proc.returncode != 0:
        return False, [], (proc.stderr.strip() or proc.stdout.strip())[:300]
    try:
        payload = json.loads(proc.stdout)
        created = payload.get("created", []) if isinstance(payload, dict) else []
        return True, created if isinstance(created, list) else [], ""
    except json.JSONDecodeError as exc:
        return False, [], str(exc)


def apply_update(repo_root: Path, remote: str = "origin", workspace_override: Path | None = None) -> tuple[int, dict]:
    validate_remote_name(remote)
    rc, stdout, stderr = _run_git(repo_root, "status", "--porcelain")
    if rc != 0:
        return 1, {"status": "error", "detail": stderr.strip()[:200]}
    if stdout.strip():
        return 2, {
            "status": "dirty_worktree",
            "detail": "Uncommitted changes detected; commit or stash before pulling upstream.",
        }

    _, before_out, _ = _run_git(repo_root, "rev-parse", "HEAD")
    before_sha = before_out.strip()
    rc, pull_out, pull_err = _run_git(repo_root, "pull", "--ff-only", "--", remote)
    if rc != 0:
        return 1, {
            "status": "pull_failed",
            "detail": (pull_err.strip() or pull_out.strip())[:300],
        }

    _, after_out, _ = _run_git(repo_root, "rev-parse", "HEAD")
    after_sha = after_out.strip()
    changed_files: list[str] = []
    if before_sha and after_sha and before_sha != after_sha:
        diff_rc, diff_out, _ = _run_git(repo_root, "diff", "--name-only", f"{before_sha}..{after_sha}")
        if diff_rc == 0:
            changed_files = [line.strip() for line in diff_out.splitlines() if line.strip()]

    ok, created, boot_err = _run_bootstrap_subprocess(repo_root, workspace_override)
    if not ok:
        return 1, {
            "status": "bootstrap_failed",
            "before": before_sha[:12],
            "after": after_sha[:12],
            "detail": boot_err,
        }

    reload_recommended = any(
        changed == "AGENTS.md" or changed.startswith(".pi/") for changed in changed_files
    )
    return 0, {
        "status": "updated" if before_sha != after_sha else "up_to_date",
        "before": before_sha[:12],
        "after": after_sha[:12],
        "changed_files": changed_files,
        "bootstrapped": created,
        "reload_recommended": reload_recommended,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Read-only check for upstream commits (never modifies the tree)")
    parser.add_argument("--no-fetch", action="store_true", help="Skip git fetch when used with --check")
    parser.add_argument("--remote", default="origin", help="Git remote name (default: origin)")
    parser.add_argument("--workspace", type=Path, default=None, help="Target workspace directory override")
    args = parser.parse_args(argv)

    try:
        validate_remote_name(args.remote)
    except ValueError as exc:
        parser.error(str(exc))

    repo_root = Path(__file__).resolve().parent.parent
    if args.check:
        report = check_upstream(repo_root, remote=args.remote, fetch=not args.no_fetch)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    rc, report = apply_update(repo_root, remote=args.remote, workspace_override=args.workspace)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
