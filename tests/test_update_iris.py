"""scripts/update_iris.py を一時 Git リポジトリで検証する。"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import update_iris  # noqa: E402

SCRIPTS = (
    "bootstrap_workspace.py",
    "check_no_site_data.py",
    "heartbeat_preflight.py",
    "iris_state.py",
    "memory_cli.py",
    "update_iris.py",
)


class UpdateIrisTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        config = self.base / "gitconfig"
        # 実行機の hooks・署名・autocrlf と、実在の workspace から切り離す。
        config.write_text("[gc]\n\tauto = 0\n[maintenance]\n\tauto = false\n", encoding="utf-8")
        env = mock.patch.dict(
            os.environ,
            {
                "GIT_CONFIG_GLOBAL": str(config),
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_AUTHOR_NAME": "Test",
                "GIT_AUTHOR_EMAIL": "tester",
                "GIT_COMMITTER_NAME": "Test",
                "GIT_COMMITTER_EMAIL": "tester",
            },
        )
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("IRIS_WORKSPACE_DIR", None)

        self.origin = self.base / "origin.git"
        self.seed = self.base / "seed"
        self.clone = self.base / "clone"
        self.git(self.base, "init", "--bare", "--initial-branch=main", str(self.origin))
        self.git(self.base, "init", "--initial-branch=main", str(self.seed))
        (self.seed / "scripts").mkdir()
        for name in SCRIPTS:
            shutil.copyfile(REPO_ROOT / "scripts" / name, self.seed / "scripts" / name)
        shutil.copytree(REPO_ROOT / "templates", self.seed / "templates")
        shutil.copyfile(REPO_ROOT / ".gitignore", self.seed / ".gitignore")
        self.git(self.seed, "add", ".")
        self.git(self.seed, "commit", "-m", "init")
        self.git(self.seed, "remote", "add", "origin", str(self.origin))
        self.git(self.seed, "push", "origin", "main")
        self.git(self.base, "clone", str(self.origin), str(self.clone))

    def git(self, cwd: Path, *args: str) -> str:
        proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, encoding="utf-8", check=False)
        self.assertEqual(proc.returncode, 0, msg=f"git {args}: {proc.stderr}")
        return proc.stdout.strip()

    def write(self, root: Path, relative: str, text: str) -> Path:
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))
        return path

    def publish(self, relative: str, text: str) -> None:
        self.write(self.seed, relative, text)
        self.git(self.seed, "add", "--force", "--", relative)
        self.git(self.seed, "commit", "-m", f"add {relative}")
        self.git(self.seed, "push", "origin", "main")

    def head(self) -> str:
        return self.git(self.clone, "rev-parse", "HEAD")

    def snapshot(self) -> dict[str, bytes]:
        workspace = self.clone / "workspace"
        return {p.relative_to(workspace).as_posix(): p.read_bytes() for p in workspace.rglob("*") if p.is_file()}

    def assert_stopped(self, status: str, code: int = 2) -> dict:
        before = self.head()
        rc, report = update_iris.apply_update(self.clone)
        self.assertEqual((rc, report["status"]), (code, status), msg=report)
        self.assertTrue(report["next"] and report["detail"])
        self.assertEqual(self.head(), before)
        return report

    def test_clean_fast_forward_keeps_workspace_and_adds_new_templates(self) -> None:
        rc, report = update_iris.apply_update(self.clone)
        self.assertEqual((rc, report["status"]), (0, "up_to_date"), msg=report)
        self.write(self.clone, "workspace/IRIS.md", "site persona\n")
        self.write(self.clone, "workspace/memory/USER.md", "# User Profile\n\n<!-- ENTRIES -->\nmine\n")
        self.write(self.clone, "workspace/notes/local.md", "note\n")
        kept = self.snapshot()
        self.publish("AGENTS.md", "# v2\n")
        self.publish("templates/extra.md", "extra\n")
        self.publish("templates/IRIS.md", "# upstream persona\n")

        rc, report = update_iris.apply_update(self.clone)

        self.assertEqual((rc, report["status"]), (0, "updated"), msg=report)
        self.assertEqual(self.head(), self.git(self.seed, "rev-parse", "HEAD"))
        self.assertTrue(report["reload_recommended"])
        self.assertEqual(report["checks"], {"site_data": "ok", "memory": "ok"})
        self.assertEqual(self.snapshot(), {**kept, "extra.md": b"extra\n"})

    def test_shared_skill_and_pi_updates_recommend_reload(self) -> None:
        for relative, expected in (
            ("docs/note.md", False),
            (".agents/skills/probe/SKILL.md", True),
            (".pi/settings.json", True),
        ):
            with self.subTest(relative):
                self.publish(relative, "{}\n")
                rc, report = update_iris.apply_update(self.clone)
                self.assertEqual((rc, report["status"]), (0, "updated"), msg=report)
                self.assertEqual(report["reload_recommended"], expected)

    def test_cli_check_reports_update_without_touching_the_tree(self) -> None:
        self.publish("AGENTS.md", "# v2\n")
        before = self.head()

        def cli(*args: str) -> tuple[int, dict]:
            proc = subprocess.run(
                [sys.executable, str(self.clone / "scripts" / "update_iris.py"), *args],
                cwd=self.base,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            return proc.returncode, json.loads(proc.stdout)

        rc, report = cli("--check")
        self.assertEqual((rc, report["status"], report["behind"]), (0, "update_available", 1), msg=report)
        self.assertEqual(report["changed_files"], ["AGENTS.md"])
        self.assertEqual(len(report["incoming"]), 1)
        self.assertEqual(self.head(), before)
        self.assertFalse((self.clone / "workspace").exists())
        self.assertFalse((self.clone / "AGENTS.md").exists())

        self.write(self.clone, "untracked.txt", "x\n")
        rc, report = cli("--check")
        self.assertEqual((rc, report["status"]), (2, "dirty_worktree"), msg=report)

    def test_dirty_worktree_stops_and_keeps_changes(self) -> None:
        self.publish("AGENTS.md", "# v2\n")
        for relative in ("untracked.txt", "templates/IRIS.md"):
            with self.subTest(relative):
                path = self.write(self.clone, relative, "local edit\n")
                self.assert_stopped("dirty_worktree")
                self.assertEqual(path.read_bytes(), b"local edit\n")
                self.git(self.clone, "stash", "push", "--include-untracked")
        self.assertFalse((self.clone / "workspace").exists())

    def test_non_main_and_detached_head_stop(self) -> None:
        self.publish("AGENTS.md", "# v2\n")
        self.git(self.clone, "switch", "-c", "topic")
        self.assert_stopped("not_main_branch")
        self.git(self.clone, "switch", "--detach")
        self.assert_stopped("detached_head")

    def test_diverged_stops_and_local_only_commit_is_reported(self) -> None:
        self.write(self.clone, "local.txt", "local\n")
        self.git(self.clone, "add", ".")
        self.git(self.clone, "commit", "-m", "local")
        rc, report = update_iris.apply_update(self.clone)
        self.assertEqual((rc, report["status"], report["ahead"]), (0, "ahead", 1), msg=report)
        self.publish("AGENTS.md", "# v2\n")
        self.assert_stopped("diverged")

    def test_upstream_never_overwrites_workspace_or_ignored_local_files(self) -> None:
        ignored = self.write(self.clone, "local.zip", "mine\n")
        self.publish("local.zip", "upstream\n")
        self.assert_stopped("merge_blocked")
        self.assertEqual(ignored.read_bytes(), b"mine\n")
        ignored.unlink()
        self.assertEqual(update_iris.apply_update(self.clone)[0], 0)

        persona = self.write(self.clone, "workspace/IRIS.md", "mine\n")
        self.publish("Workspace/IRIS.md", "upstream\n")
        report = self.assert_stopped("workspace_conflict")
        self.assertEqual(report["conflicts"], ["Workspace/IRIS.md"])
        self.assertEqual(persona.read_bytes(), b"mine\n")

    def test_relocated_workspace_inside_the_checkout_is_protected(self) -> None:
        self.publish(".tmp/site-ws/notes/new.md", "upstream\n")
        with mock.patch.dict(os.environ, {"IRIS_WORKSPACE_DIR": str(self.clone / ".tmp" / "site-ws")}):
            report = self.assert_stopped("workspace_conflict")
        self.assertEqual(report["conflicts"], [".tmp/site-ws/notes/new.md"])
        # --workspace と、checkout 内へ向くリンクも同じ実体として扱う。
        (self.clone / ".tmp" / "site-ws").mkdir(parents=True)
        link = self.base / "ws-link"
        try:
            link.symlink_to(self.clone / ".tmp" / "site-ws", target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"symlink を作れない環境: {exc}")
        report = update_iris.check_upstream(self.clone, workspace_override=link)
        self.assertEqual(report["status"], "workspace_conflict", msg=report)

    def test_workspace_names_match_regardless_of_normalization_and_control_characters(self) -> None:
        names = [("\u00e9", "e\u0301")]
        if os.name != "nt":  # Windows はファイル名に CR を使えない。
            names.append(("a\rb", "a\rb"))
        for local, upstream in names:
            with self.subTest(upstream=ascii(upstream)):
                self.publish(f".tmp/{upstream}/new.md", "upstream\n")
                report = update_iris.check_upstream(self.clone, workspace_override=self.clone / ".tmp" / local)
                self.assertEqual(report["status"], "workspace_conflict", msg=report)

    def test_branch_switched_during_the_update_is_neither_merged_nor_reported_current(self) -> None:
        before = self.head()
        real_git = update_iris._git

        def apply_while_switching(trigger: tuple[str, ...], start: str) -> None:
            def switching_git(root: Path, *args: str, **kwargs: object) -> tuple[int, str, str]:
                result = real_git(root, *args, **kwargs)
                if args[: len(trigger)] == trigger:
                    self.git(self.clone, "switch", "-C", "topic", start)
                return result

            with mock.patch.object(update_iris, "_git", switching_git):
                rc, report = update_iris.apply_update(self.clone)
            self.assertEqual((rc, report["status"] in ("checkout_changed", "not_main_branch")), (2, True), msg=report)
            self.assertEqual(self.git(self.clone, "rev-parse", "main"), before)
            self.git(self.clone, "switch", "main")

        # 更新が無くても、途中で切り替わったら成功にしない。
        apply_while_switching(("rev-parse", "HEAD"), "main")
        self.publish("AGENTS.md", "# v2\n")
        for trigger, start in (
            (("fetch",), "main"),  # 検査の前
            (("rev-parse", "HEAD"), "origin/main"),  # 状態を読んだ直後に、更新済みの枝へ
            (("diff",), "main"),  # 検査の途中
        ):
            with self.subTest(trigger):
                apply_while_switching(trigger, start)

        # git を呼ばない workspace 判定の最中も、検査の途中として扱う。
        real_prefixes = update_iris._protected_prefixes

        def switching_prefixes(*args: object) -> set[tuple[str, ...]]:
            self.git(self.clone, "switch", "-C", "topic", "main")
            return real_prefixes(*args)

        with mock.patch.object(update_iris, "_protected_prefixes", switching_prefixes):
            rc, report = update_iris.apply_update(self.clone)
        self.assertEqual((rc, report["status"]), (2, "checkout_changed"), msg=report)
        self.assertEqual(self.head(), before)

    def test_inherited_git_variables_do_not_redirect_health_checks(self) -> None:
        self.publish("leak.txt", "host " + ".".join(("192", "168", "1", "1")) + "\n")
        decoy = self.base / "decoy"
        self.git(self.base, "init", "--initial-branch=main", str(decoy))
        with mock.patch.dict(os.environ, {"GIT_DIR": str(decoy / ".git"), "GIT_WORK_TREE": str(decoy)}):
            rc, report = update_iris.apply_update(self.clone)
        self.assertEqual((rc, report["status"]), (1, "health_check_failed"), msg=report)

    def test_health_checks_do_not_follow_links_or_quote_local_data(self) -> None:
        secret = ".".join(("192", "168", "7", "7"))
        self.write(self.clone, "workspace/notes/local.md", f"{secret}\n")
        try:
            (self.seed / "link.txt").symlink_to("workspace/notes/local.md")
        except OSError as exc:
            self.skipTest(f"symlink を作れない環境: {exc}")
        self.git(self.seed, "add", "link.txt")
        self.git(self.seed, "commit", "-m", "link")
        self.git(self.seed, "push", "origin", "main")
        rc, report = update_iris.apply_update(self.clone)
        self.assertEqual((rc, report["status"]), (0, "updated"), msg=report)
        self.publish("leak.txt", f"{secret}\n")
        rc, report = update_iris.apply_update(self.clone)
        self.assertEqual((rc, report["status"]), (1, "health_check_failed"), msg=report)
        self.assertNotIn(secret, json.dumps(report))

    def test_removed_health_check_script_is_a_failure(self) -> None:
        self.git(self.seed, "rm", "--quiet", "scripts/check_no_site_data.py")
        self.git(self.seed, "commit", "-m", "drop check")
        self.git(self.seed, "push", "origin", "main")
        rc, report = update_iris.apply_update(self.clone)
        self.assertEqual((rc, report["status"]), (1, "health_check_failed"), msg=report)
        self.assertNotEqual(report["checks"]["site_data"], "ok")

    def test_merge_failing_after_writing_files_is_not_reported_as_a_safe_stop(self) -> None:
        self.publish("AGENTS.md", "# v2\n")
        before = self.head()
        lock = self.write(self.clone, ".git/refs/heads/main.lock", "")

        rc, report = update_iris.apply_update(self.clone)

        self.assertEqual((rc, report["status"]), (1, "partial_update"), msg=report)
        self.assertEqual(self.head(), before)
        # 案内どおりの手順で回復できること。
        lock.unlink()
        recovery = next(step for step in report["next"] if step.startswith("git merge "))
        self.git(self.clone, *recovery.split()[1:])
        rc, report = update_iris.apply_update(self.clone)
        self.assertEqual((rc, report["status"]), (0, "up_to_date"), msg=report)

    def test_unreachable_remote_and_foreign_checkout_are_errors(self) -> None:
        self.git(self.clone, "remote", "set-url", "origin", str(self.base / "missing.git"))
        self.assert_stopped("offline_or_error", code=1)
        nested = self.clone / "templates"
        self.assertEqual(update_iris.check_upstream(nested, fetch=False)["status"], "not_a_repository")
        with self.assertRaises(ValueError):
            update_iris.check_upstream(self.clone, remote="--upload-pack=evil", fetch=False)

    def test_failed_health_checks_are_reported_after_the_update(self) -> None:
        self.write(self.clone, "workspace/memory/candidates.md", "<!-- CANDIDATES -->\nbroken\n")
        self.publish("leak.txt", "host " + ".".join(("192", "168", "1", "1")) + "\n")

        rc, report = update_iris.apply_update(self.clone)

        self.assertEqual((rc, report["status"]), (1, "health_check_failed"), msg=report)
        self.assertEqual(self.head(), self.git(self.seed, "rev-parse", "HEAD"))
        self.assertEqual(sorted(k for k, v in report["checks"].items() if v != "ok"), ["memory", "site_data"])
        self.assertEqual(len(report["next"]), 2)


if __name__ == "__main__":
    unittest.main()
