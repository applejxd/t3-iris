#!/usr/bin/env python3
"""Check for or safely apply upstream t3-iris updates without touching site-local workspace data.

The update is fetch + ``merge --ff-only --no-overwrite-ignore`` of the inspected commit on
``main``; nothing is stashed, reset, rebased or switched.

Exit codes: 0 = current or updated, 2 = stopped safely (needs a human), 1 = error.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import unicodedata
from pathlib import Path

REMOTE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
UPDATE_BRANCH = "main"
GIT_TIMEOUT_SECONDS = 20
FETCH_TIMEOUT_SECONDS = 60
SCRIPT_TIMEOUT_SECONDS = 60
MAX_LISTED = 20
PYTHON = "py -3" if os.name == "nt" else "python3"
RERUN = f"{PYTHON} scripts/update_iris.py を再実行（--remote / --workspace は同じ値で、--check は外す）"

STOPPED_STATUSES = frozenset(
    {
        "no_commits",
        "detached_head",
        "not_main_branch",
        "dirty_worktree",
        "diverged",
        "workspace_conflict",
        "merge_blocked",
        "checkout_changed",
    }
)
ERROR_STATUSES = frozenset(
    {
        "not_a_repository",
        "offline_or_error",
        "no_upstream",
        "error",
        "partial_update",
        "bootstrap_failed",
        "health_check_failed",
    }
)
HEALTH_CHECKS = (("site_data", "check_no_site_data.py", ()), ("memory", "memory_cli.py", ("list",)))


def exit_code(status: str) -> int:
    if status in STOPPED_STATUSES:
        return 2
    return 1 if status in ERROR_STATUSES else 0


def validate_remote_name(remote: str) -> str:
    if not isinstance(remote, str) or not REMOTE_NAME_RE.fullmatch(remote):
        raise ValueError(f"Invalid git remote name: {remote!r}")
    return remote


def _run(cmd: list[str], cwd: Path, env: dict[str, str], timeout: int | None) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        return -1, "", f"timed out after {timeout}s"
    except OSError as exc:
        return -1, "", str(exc)
    # Not text mode: universal newlines would rewrite a CR inside a file name.
    stdout, stderr = (stream.decode("utf-8", "surrogateescape") for stream in (proc.stdout, proc.stderr))
    return proc.returncode, stdout, stderr


def _clean_env() -> dict[str, str]:
    """Environment without variables that would point git (also inside health checks) elsewhere."""
    env = dict(os.environ)
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY"):
        env.pop(name, None)
    return env


def _git(repo_root: Path, *args: str, timeout: int | None = GIT_TIMEOUT_SECONDS) -> tuple[int, str, str]:
    env = _clean_env()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env.setdefault("GIT_SSH_COMMAND", "ssh -o BatchMode=yes")
    return _run(["git", *args], repo_root, env, timeout)


def _stop(report: dict, status: str, detail: str, *next_steps: str) -> dict:
    report.update(status=status, detail=detail, next=list(next_steps))
    return report


def _path_key(parts: tuple[str, ...] | list[str]) -> tuple[str, ...]:
    # Case- and normalization-insensitive file systems write "Workspace/..." into workspace/.
    return tuple(unicodedata.normalize("NFC", part).casefold() for part in parts)


def _head_state(repo_root: Path) -> tuple[str, str]:
    """(branch or "" when detached, HEAD commit)."""
    rc, stdout, _ = _git(repo_root, "symbolic-ref", "--quiet", "--short", "HEAD")
    branch = stdout.strip() if rc == 0 else ""
    return branch, _git(repo_root, "rev-parse", "HEAD")[1].strip()


def _protected_prefixes(repo_root: Path, workspace_override: Path | None) -> set[tuple[str, ...]]:
    """Normalized checkout-relative directories holding site data: workspace/ and the configured workspace."""
    paths = [repo_root / "workspace"]
    configured = os.environ.get("IRIS_WORKSPACE_DIR", "").strip()
    if workspace_override is not None:
        paths.append(workspace_override)
    elif configured:
        paths.append(repo_root / configured)
    prefixes = {_path_key(("workspace",))}
    for path in paths:
        # Both spellings: the link inside the checkout, and the directory it points to.
        for candidate in (Path(os.path.abspath(path)), path.resolve()):
            for parent in (candidate, *candidate.parents):
                if parent.exists() and os.path.samefile(parent, repo_root):
                    prefixes.add(_path_key(candidate.relative_to(parent).parts))
                    break
    return prefixes


def check_upstream(
    repo_root: Path, remote: str = "origin", fetch: bool = True, workspace_override: Path | None = None
) -> dict:
    """Inspect the checkout against <remote>/main. Only remote-tracking refs may change."""
    validate_remote_name(remote)
    upstream = f"{remote}/{UPDATE_BRANCH}"
    report: dict = {"status": "", "branch": "", "upstream": upstream, "ahead": 0, "behind": 0}

    rc, stdout, stderr = _git(repo_root, "rev-parse", "--show-toplevel")
    if rc != 0 or not os.path.samefile(stdout.strip(), repo_root):
        # A copy without .git must never update whatever repository happens to surround it.
        return _stop(report, "not_a_repository", stderr.strip()[:200] or "この場所は Git checkout の直下ではありません。")
    if _git(repo_root, "rev-parse", "--verify", "HEAD")[0] != 0:
        return _stop(report, "no_commits", "コミットがありません。clone し直してください。")

    if fetch:
        refspec = f"+refs/heads/{UPDATE_BRANCH}:refs/remotes/{upstream}"
        rc, _, stderr = _git(repo_root, "fetch", "--quiet", "--", remote, refspec, timeout=FETCH_TIMEOUT_SECONDS)
        if rc != 0:
            return _stop(report, "offline_or_error", stderr.strip()[:200], f"git fetch {remote}")
    rc, stdout, stderr = _git(repo_root, "rev-parse", "--verify", f"refs/remotes/{upstream}^{{commit}}")
    if rc != 0:
        return _stop(report, "no_upstream", f"{upstream} がありません。", "git remote -v", f"git fetch {remote}")
    target = report["target"] = stdout.strip()
    # One snapshot, read after the slow fetch: compare against this commit, not whatever HEAD becomes.
    branch, head = _head_state(repo_root)
    report.update(branch=branch, head=head)

    rc, stdout, stderr = _git(repo_root, "rev-list", "--left-right", "--count", f"{head}...{target}")
    parts = stdout.split()
    if rc != 0 or len(parts) != 2:
        return _stop(report, "error", stderr.strip()[:200])
    ahead, behind = report["ahead"], report["behind"] = int(parts[0]), int(parts[1])

    rc, stdout, stderr = _git(repo_root, "--no-optional-locks", "status", "--porcelain", "--untracked-files=normal")
    if rc != 0:
        return _stop(report, "error", stderr.strip()[:200])
    dirty = stdout.splitlines()

    changed: list[str] = []
    if behind:
        report["incoming"] = _git(repo_root, "log", "--format=%h %s", "-n", str(MAX_LISTED), f"{head}..{target}")[1].splitlines()
        rc, stdout, stderr = _git(repo_root, "diff", "--name-only", "-z", "--no-renames", f"{head}...{target}")
        if rc == 0:
            changed = [name for name in stdout.split("\0") if name]
        elif not ahead:
            # Without the file list the workspace guard cannot run, so do not go on.
            return _stop(report, "error", stderr.strip()[:200])
    report["changed_files"] = changed
    report["reload_recommended"] = any(name == "AGENTS.md" or name.startswith((".pi/", ".agents/")) for name in changed)

    # zip() also matches a file that would replace a parent directory of the workspace.
    prefixes = _protected_prefixes(repo_root, workspace_override)
    conflicts = [
        name
        for name in changed
        if any(all(a == b for a, b in zip(_path_key(name.split("/")), prefix)) for prefix in prefixes)
    ]
    # Last step of the inspection: add no slow work between this and the merge.
    if _head_state(repo_root) != (branch, head):
        return _stop(report, "checkout_changed", "検査中にブランチか HEAD が変わりました。何も適用していません。", RERUN)
    if not branch:
        return _stop(report, "detached_head", "HEAD が detached です。", f"git switch {UPDATE_BRANCH}", RERUN)
    if branch != UPDATE_BRANCH:
        return _stop(
            report,
            "not_main_branch",
            f"更新するのは {UPDATE_BRANCH} だけです（現在: {branch}）。linked worktree では本体 checkout で実行してください。",
            f"git switch {UPDATE_BRANCH}",
            RERUN,
        )
    if dirty:
        report["dirty"] = dirty[:MAX_LISTED]
        return _stop(
            report,
            "dirty_worktree",
            "未コミットの変更があります。コミットするか退避してください（ignored の workspace/ は退避対象外です）。",
            "git stash push --include-untracked",
            RERUN,
            "git stash pop",
        )
    if ahead and behind:
        return _stop(
            report,
            "diverged",
            f"ローカル {UPDATE_BRANCH} と {upstream} が分岐しています。内容を確認してから取り込んでください。",
            f"git log --oneline --left-right HEAD...{upstream}",
            f"git rebase {upstream}",
        )
    if conflicts:
        report["conflicts"] = conflicts[:MAX_LISTED]
        return _stop(
            report,
            "workspace_conflict",
            "upstream が workspace（拠点データの置き場）配下を追跡しています。適用しません。upstream 側か置き場を直してください。",
            f"git diff --name-only HEAD...{upstream}",
        )
    if behind:
        return _stop(report, "update_available", f"{behind} 件の更新があります。", RERUN)
    if ahead:
        return _stop(report, "ahead", f"未 push のローカルコミットが {ahead} 件あります。", f"git log --oneline {upstream}..HEAD")
    report["status"] = "up_to_date"
    return report


def _script_env(workspace_override: Path | None) -> dict[str, str]:
    env = {**_clean_env(), "PYTHONIOENCODING": "utf-8"}
    if workspace_override is not None:
        env["IRIS_WORKSPACE_DIR"] = str(workspace_override.resolve())
    return env


def _run_bootstrap(repo_root: Path, env: dict[str, str]) -> tuple[bool, list[str], str]:
    script = repo_root / "scripts" / "bootstrap_workspace.py"
    rc, stdout, stderr = _run([sys.executable, str(script)], repo_root, env, SCRIPT_TIMEOUT_SECONDS)
    if rc != 0:
        return False, [], (stderr.strip() or stdout.strip())[:300]
    try:
        payload = json.loads(stdout)
    except json.JSONDecodeError as exc:
        return False, [], str(exc)
    created = payload.get("created", []) if isinstance(payload, dict) else []
    return True, created if isinstance(created, list) else [], ""


def _run_health_checks(repo_root: Path, env: dict[str, str]) -> dict[str, str]:
    """Run the read-only checks shipped with the (possibly just updated) checkout.

    A missing script fails. Their output is not copied, as it can quote local files.
    """
    checks: dict[str, str] = {}
    for name, filename, args in HEALTH_CHECKS:
        script = repo_root / "scripts" / filename
        rc = _run([sys.executable, str(script), *args], repo_root, env, SCRIPT_TIMEOUT_SECONDS)[0]
        checks[name] = "ok" if rc == 0 else f"failed (exit {rc})"
    return checks


def apply_update(repo_root: Path, remote: str = "origin", workspace_override: Path | None = None) -> tuple[int, dict]:
    report = check_upstream(repo_root, remote=remote, workspace_override=workspace_override)
    status = report["status"]
    if exit_code(status):
        return exit_code(status), report

    if status == "update_available":
        before = report["head"]
        # Not `git pull`: apply exactly the inspected commit, and keep ignored local files.
        # No timeout, because killing git half way through a checkout would leave a mixed tree.
        rc, stdout, stderr = _git(
            repo_root, "merge", "--ff-only", "--no-overwrite-ignore", "--quiet", report["target"], timeout=None
        )
        if rc != 0:
            detail = (stderr.strip() or stdout.strip())[:500]
            # Git can fail after writing files (e.g. a stale ref lock), so "blocked" must be verified.
            status_rc, dirty, _ = _git(repo_root, "--no-optional-locks", "status", "--porcelain", "--untracked-files=normal")
            if status_rc == 0 and not dirty and _git(repo_root, "rev-parse", "HEAD")[1].strip() == before:
                _stop(report, "merge_blocked", detail, "detail の原因（上書きされるファイル・*.lock）を取り除く", RERUN)
            else:
                _stop(
                    report,
                    "partial_update",
                    f"更新が途中で止まり、作業ツリーが変わった可能性があります。stash や reset はしないでください。{detail}",
                    "git status --short",
                    "他の git プロセスが無いことを確認し、detail の原因（*.lock など）を取り除く",
                    f"git merge --ff-only --no-overwrite-ignore {report['target']}",
                    RERUN,
                )
            return exit_code(report["status"]), report
        report.update(status="updated", before=before[:12], after=report["target"][:12], behind=0)
        for key in ("detail", "next"):
            report.pop(key, None)

    env = _script_env(workspace_override)
    ok, created, error = _run_bootstrap(repo_root, env)
    report["bootstrapped"] = created
    if not ok:
        _stop(report, "bootstrap_failed", error, f"{PYTHON} scripts/bootstrap_workspace.py")
        return exit_code(report["status"]), report

    checks = report["checks"] = _run_health_checks(repo_root, env)
    failed = [name for name, result in checks.items() if result != "ok"]
    if failed:
        _stop(
            report,
            "health_check_failed",
            f"ヘルスチェックに失敗しました: {', '.join(failed)}（詳細は next のコマンドで確認。取り込み済みの更新は戻しません）。",
            *(
                f"{PYTHON} scripts/{filename} {' '.join(args)}".rstrip()
                for name, filename, args in HEALTH_CHECKS
                if name in failed
            ),
        )
    return exit_code(report["status"]), report


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--check", action="store_true", help="Dry run: fetch and report, never modify the tree")
    parser.add_argument("--no-fetch", action="store_true", help="Skip git fetch (only with --check)")
    parser.add_argument("--remote", default="origin", help="Git remote name (default: origin)")
    parser.add_argument("--workspace", type=Path, default=None, help="Target workspace directory override")
    args = parser.parse_args(argv)

    try:
        validate_remote_name(args.remote)
    except ValueError as exc:
        parser.error(str(exc))
    if args.no_fetch and not args.check:
        parser.error("--no-fetch needs --check.")

    repo_root = Path(__file__).resolve().parent.parent
    if args.check:
        report = check_upstream(
            repo_root, remote=args.remote, fetch=not args.no_fetch, workspace_override=args.workspace
        )
        rc = exit_code(report["status"])
    else:
        rc, report = apply_update(repo_root, remote=args.remote, workspace_override=args.workspace)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
