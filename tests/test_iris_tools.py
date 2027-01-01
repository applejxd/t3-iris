from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import bootstrap_workspace  # noqa: E402
import check_no_site_data  # noqa: E402
import host_transfer  # noqa: E402


class HostTransferTests(unittest.TestCase):
    def test_scan_excludes_git_by_default_and_guards_git_config_and_hooks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "git-proj"
            (src / ".git" / "hooks").mkdir(parents=True)
            (src / ".git" / "config").write_text("[remote]\nurl=https://u:tok@x\n", encoding="utf-8")
            (src / ".git" / "hooks" / "post-checkout").write_text("#!/bin/sh\n", encoding="utf-8")
            (src / "app.py").write_text("x = 1\n", encoding="utf-8")

            default_report = host_transfer.scan_directory(src)
            self.assertEqual([f["path"] for f in default_report["files"]], ["app.py"])
            self.assertIn(".git", default_report["skipped_dirs"])

            with_git = host_transfer.scan_directory(src, include_git=True)
            paths = sorted(f["path"] for f in with_git["files"])
            self.assertEqual(paths, [".git/config", "app.py"])
            self.assertIn(".git/hooks", with_git["skipped_dirs"])
            self.assertIn(".git/config", with_git["secret_candidates"])

    def test_scan_and_pack_secrets_empty_dirs_and_nested_out_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = base / "sample-app"
            (src / "src").mkdir(parents=True)
            (src / "empty_dir").mkdir(parents=True)
            (src / ".aws").mkdir(parents=True)
            (src / "node_modules" / "pkg").mkdir(parents=True)
            (src / ".venv" / "lib").mkdir(parents=True)

            (src / "src" / "main.py").write_text("print('ok')\n", encoding="utf-8")
            (src / ".env.example").write_text("API_KEY=placeholder\n", encoding="utf-8")
            (src / "prod.env").write_text("API_KEY=super-secret\n", encoding="utf-8")
            (src / ".aws" / "credentials").write_text("[default]\n", encoding="utf-8")
            (src / "node_modules" / "pkg" / "index.js").write_text("ignored\n", encoding="utf-8")
            (src / ".venv" / "lib" / "site.py").write_text("ignored\n", encoding="utf-8")

            report = host_transfer.scan_directory(src)
            self.assertEqual(
                sorted(f["path"] for f in report["files"]),
                [".aws/credentials", ".env.example", "prod.env", "src/main.py"],
            )
            self.assertEqual(
                sorted(report["secret_candidates"]),
                [".aws/credentials", "prod.env"],
            )
            self.assertEqual(report["empty_dirs"], ["empty_dir"])

            # Nested staging inside src must not re-pack itself on second run
            nested_out = src / ".tmp_transfer"
            self.assertEqual(
                host_transfer.main(["pack", str(src), "--out-dir", str(nested_out)]),
                2,
            )
            self.assertEqual(
                host_transfer.main(
                    ["pack", str(src), "--out-dir", str(nested_out), "--exclude-secrets"]
                ),
                0,
            )
            self.assertEqual(
                host_transfer.main(
                    ["pack", str(src), "--out-dir", str(nested_out), "--exclude-secrets"]
                ),
                0,
            )

            archive = nested_out / "sample-app.tar.gz"
            manifest = nested_out / "sample-app.manifest.json"
            dest = base / "restored"
            self.assertEqual(
                host_transfer.main(["verify", str(archive), "--manifest", str(manifest)]),
                0,
            )
            self.assertEqual(
                host_transfer.main(
                    ["unpack", str(archive), "--dest", str(dest), "--manifest", str(manifest)]
                ),
                0,
            )
            self.assertTrue((dest / "src" / "main.py").is_file())
            self.assertTrue((dest / "empty_dir").is_dir())
            self.assertTrue((dest / ".env.example").is_file())
            self.assertFalse((dest / "prod.env").exists())
            self.assertFalse((dest / ".aws" / "credentials").exists())
            self.assertFalse((dest / ".tmp_transfer").exists())

            # Non-empty destination without --overwrite is rejected
            self.assertEqual(
                host_transfer.main(["unpack", str(archive), "--dest", str(dest)]),
                1,
            )

    def test_unpack_rejects_traversal_ads_reserved_names_case_collision_and_links(self) -> None:
        bad_names = [
            "../escaped.txt",
            "/etc/passwd",
            "C:/Windows/win.ini",
            "dir\\back.txt",
            "dir/file.txt:ads",
            "CON.txt",
            "dir/trailing.",
        ]
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            dest = base / "target"
            for idx, bad in enumerate(bad_names):
                evil_tar = base / f"evil_{idx}.tar.gz"
                with tarfile.open(evil_tar, mode="w:gz") as tf:
                    info = tarfile.TarInfo(name=bad)
                    payload = b"owned"
                    info.size = len(payload)
                    tf.addfile(info, io.BytesIO(payload))
                self.assertEqual(
                    host_transfer.main(["unpack", str(evil_tar), "--dest", str(dest)]),
                    1,
                    msg=f"Expected rejection for {bad!r}",
                )

            # Case collision inside tar
            collision_tar = base / "collision.tar.gz"
            with tarfile.open(collision_tar, mode="w:gz") as tf:
                for name in ("Readme.md", "readme.md"):
                    info = tarfile.TarInfo(name=name)
                    info.size = 1
                    tf.addfile(info, io.BytesIO(b"a"))
            self.assertEqual(
                host_transfer.main(["unpack", str(collision_tar), "--dest", str(dest)]),
                1,
            )

            # Leading "./" entries in standard tarballs are accepted safely
            dot_slash_tar = base / "dotslash.tar.gz"
            with tarfile.open(dot_slash_tar, mode="w:gz") as tf:
                root_dir = tarfile.TarInfo(name="./")
                root_dir.type = tarfile.DIRTYPE
                tf.addfile(root_dir)
                item = tarfile.TarInfo(name="./ok.txt")
                item.size = 2
                tf.addfile(item, io.BytesIO(b"hi"))
            ok_dest = base / "dotslash_out"
            self.assertEqual(
                host_transfer.main(["unpack", str(dot_slash_tar), "--dest", str(ok_dest)]),
                0,
            )
            self.assertEqual((ok_dest / "ok.txt").read_text(encoding="utf-8"), "hi")

    def test_atomic_overwrite_preserves_existing_file_on_manifest_hash_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = base / "proj"
            src.mkdir()
            (src / "data.txt").write_text("new-content\n", encoding="utf-8")
            staging = base / "out"
            self.assertEqual(
                host_transfer.main(["pack", str(src), "--out-dir", str(staging)]),
                0,
            )
            archive = staging / "proj.tar.gz"
            manifest_path = staging / "proj.manifest.json"
            manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest_data["files"][0]["sha256"] = "0" * 64
            manifest_path.write_text(json.dumps(manifest_data), encoding="utf-8")

            dest = base / "existing"
            dest.mkdir()
            (dest / "data.txt").write_text("keep-me-intact\n", encoding="utf-8")

            rc = host_transfer.main(
                [
                    "unpack",
                    str(archive),
                    "--dest",
                    str(dest),
                    "--manifest",
                    str(manifest_path),
                    "--overwrite",
                ]
            )
            self.assertEqual(rc, 1)
            self.assertEqual((dest / "data.txt").read_text(encoding="utf-8"), "keep-me-intact\n")


class WorkspaceAndGuardTests(unittest.TestCase):
    def test_bootstrap_is_idempotent_and_preserves_edits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_root = Path(tmp)
            (fake_root / "templates" / "ops").mkdir(parents=True)
            (fake_root / "templates" / "ops" / "inbox.md").write_text(
                "# Inbox\n", encoding="utf-8"
            )
            (fake_root / "templates" / "IRIS.md").write_text(
                "# Iris Persona\n<!-- CONTENT -->\nDefault\n", encoding="utf-8"
            )
            (fake_root / "templates" / ".gitignore").write_text(
                "ops/heartbeat-state.json\n", encoding="utf-8"
            )
            first = bootstrap_workspace.bootstrap(fake_root)
            self.assertTrue(any("inbox.md" in item for item in first))
            self.assertTrue(any("IRIS.md" in item for item in first))
            self.assertTrue(any(".gitignore" in item for item in first))
            self.assertTrue((fake_root / "workspace" / "skills").is_dir())

            inbox = fake_root / "workspace" / "ops" / "inbox.md"
            inbox.write_text("# Custom mission\n", encoding="utf-8")
            iris = fake_root / "workspace" / "IRIS.md"
            iris.write_text("# Custom Iris\n", encoding="utf-8")
            second = bootstrap_workspace.bootstrap(fake_root)
            self.assertEqual(second, [])
            self.assertEqual(inbox.read_text(encoding="utf-8"), "# Custom mission\n")
            self.assertEqual(iris.read_text(encoding="utf-8"), "# Custom Iris\n")

    def test_site_data_guard_catches_leaks_forbidden_paths_and_passes_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            leaked = root / "AGENTS.md"
            fake_id = "12345678-1234-1234-1234-123456789abc"
            leaked.write_text(
                f"See t3-thread://v2/{fake_id}/abc and C:/Users/alice and box.ts.net\n",
                encoding="utf-8",
            )
            findings = check_no_site_data.scan_files(root, [leaked])
            self.assertGreaterEqual(len(findings), 3)

            (root / "workspace").mkdir()
            ws_file = root / "workspace" / "IRIS.md"
            ws_file.write_text("clean text\n", encoding="utf-8")
            (root / ".pi").mkdir()
            mcp_file = root / ".pi" / "mcp.json"
            mcp_file.write_text("{}\n", encoding="utf-8")
            local_file = root / "notes.local.md"
            local_file.write_text("local\n", encoding="utf-8")
            path_findings = check_no_site_data.scan_files(root, [ws_file, mcp_file, local_file])
            self.assertEqual(len(path_findings), 3)

        proc = subprocess.run(
            [sys.executable, str(REPO_ROOT / "scripts" / "check_no_site_data.py")],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)

    def test_decision_form_respects_iris_workspace_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ext_ws = Path(tmp) / "custom-ws"
            proc = subprocess.run(
                [sys.executable, str(REPO_ROOT / "scripts" / "decision_form.py"), "list-pending"],
                cwd=REPO_ROOT,
                env={**os.environ, "IRIS_WORKSPACE_DIR": str(ext_ws)},
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["pending_responses"], [])
            self.assertEqual(payload["active_forms"], [])


if __name__ == "__main__":
    unittest.main()
