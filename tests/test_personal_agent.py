from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import bootstrap_workspace  # noqa: E402
import heartbeat_preflight  # noqa: E402


class PersonalAgentTests(unittest.TestCase):
    def test_bootstrap_copies_markdown_templates_without_overwriting_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copytree(REPO_ROOT / "templates", root / "templates")
            workspace = root / "workspace"
            (workspace / "memory").mkdir(parents=True)
            user_file = workspace / "memory" / "USER.md"
            user_file.write_text("Keep this existing data\n", encoding="utf-8")
            bootstrap_workspace.bootstrap(root)
            self.assertEqual(user_file.read_text(encoding="utf-8"), "Keep this existing data\n")
            for name in ("IRIS.md", ".gitignore", "memory/MEMORY.md", "memory/candidates.md", "ops/followups.md", "routines/morning.md", "routines/evening.md"):
                self.assertEqual((workspace / name).read_bytes(), (root / "templates" / name).read_bytes())
            self.assertTrue((workspace / "skills").is_dir())
            self.assertFalse((workspace / "mcp.m365-readonly.example.json").exists())
            self.assertFalse((workspace / "ops" / "heartbeat-state.json").exists())
            self.assertEqual(bootstrap_workspace.bootstrap(root), [])

    def test_preflight_missing_workspace_is_read_only_and_catches_morning_at_nine(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp) / "workspace"
            for hour, minute, expected in [(8, 59, False), (9, 0, True)]:
                with self.subTest(hour=hour, minute=minute):
                    report = heartbeat_preflight.preflight(workspace, datetime(2026, 12, 12, hour, minute))
                    self.assertEqual(report["morning_catchup_needed"], expected)
                    self.assertEqual(report["heartbeat_state"], {"runs": {}})
                    self.assertEqual(report["pending_candidates"], 0)
                    self.assertEqual(report["due_followups"], [])
                    self.assertEqual(report["iris"]["source"], "template")
                    self.assertGreater(report["iris"]["used_chars"], 0)
                    self.assertLessEqual(report["iris"]["used_chars"], heartbeat_preflight.IRIS_MAX_CHARS)
                    self.assertEqual(report["iris"]["max_chars"], 1000)
                    self.assertEqual(report["memory"]["user"], {"entries": 0, "used_chars": 0, "max_chars": 1500, "usage_percent": 0})
            self.assertFalse(workspace.exists())

    def test_preflight_quiet_hours_are_start_inclusive_and_end_exclusive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            for hour, minute, expected in [(22, 59, False), (23, 0, True), (0, 0, True), (6, 59, True), (7, 0, False)]:
                with self.subTest(hour=hour, minute=minute):
                    self.assertEqual(heartbeat_preflight.preflight(workspace, datetime(2026, 12, 12, hour, minute))["quiet_hours"], expected)
            with self.assertRaisesRegex(ValueError, "Quiet hours"):
                heartbeat_preflight.preflight(workspace, datetime(2026, 12, 12), "24:00-07:00")

    def test_preflight_require_workspace_detects_missing_and_linked_worktree(self) -> None:
        script = str(REPO_ROOT / "scripts" / "heartbeat_preflight.py")
        clean_env = {k: v for k, v in os.environ.items() if k != "IRIS_WORKSPACE_DIR"}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace = root / "workspace"

            missing = subprocess.run(
                [sys.executable, script, "--workspace", str(workspace), "--now", "2026-12-14T09:00:00", "--require-workspace"],
                env=clean_env,
                capture_output=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(missing.returncode, 3)
            self.assertIn("Workspace directory not found:", missing.stderr)
            self.assertIn("bootstrap_workspace.py", missing.stderr)
            self.assertFalse(workspace.exists())

            (root / ".git").write_text("gitdir: /example/main/.git/worktrees/wt1\n", encoding="utf-8")
            worktree_missing = subprocess.run(
                [sys.executable, script, "--workspace", str(workspace), "--now", "2026-12-14T09:00:00", "--require-workspace"],
                env=clean_env,
                capture_output=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(worktree_missing.returncode, 3)
            self.assertIn("linked git worktree", worktree_missing.stderr)
            self.assertIn("defaultThreadEnvMode", worktree_missing.stderr)
            self.assertFalse(workspace.exists())

            workspace.mkdir()
            worktree_empty = subprocess.run(
                [sys.executable, script, "--workspace", str(workspace), "--now", "2026-12-14T09:00:00", "--require-workspace"],
                env=clean_env,
                capture_output=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(worktree_empty.returncode, 3)
            self.assertIn("linked git worktree", worktree_empty.stderr)

            (workspace / "ops").mkdir()
            present = subprocess.run(
                [sys.executable, script, "--workspace", str(workspace), "--now", "2026-12-14T09:00:00", "--require-workspace"],
                env=clean_env,
                capture_output=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(present.returncode, 0, msg=present.stderr)
            self.assertIn('"morning_catchup_needed": true', present.stdout)

    def test_node_formal_verification(self) -> None:
        if shutil.which("node") is None and not os.environ.get("CI"):
            self.skipTest("node is not installed in local environment")
        with tempfile.TemporaryDirectory() as tmp:
            result = subprocess.run(
                ["node", str(REPO_ROOT / "tests" / "verify_personal_agent.mjs")],
                cwd=tmp,
                env={**os.environ, "PERSONAL_AGENT_PYTHON": sys.executable, "TMPDIR": tmp, "TEMP": tmp, "TMP": tmp},
                capture_output=True,
                encoding="utf-8",
                check=False,
            )
        self.assertEqual(result.returncode, 0, msg=f"{result.stdout}\n{result.stderr}")
        self.assertIn("PASS canary audit: 6/6 mutations detected", result.stdout)


if __name__ == "__main__":
    unittest.main()
