"""The inter-process write lock shared by memory_cli.py and followup_cli.py."""

from __future__ import annotations

import contextlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = REPO_ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))

import followup_cli  # noqa: E402
import iris_state  # noqa: E402
import memory_cli  # noqa: E402

# Workers start together. With the lock they write slowly, widening the window a missing lock would lose updates in.
# Without it (the control), both of two writers read before either replaces the file, then replace it in turn.
WORKER = """
import contextlib, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import followup_cli, iris_state, memory_cli

root, kind, index, go, locked = Path(sys.argv[2]), sys.argv[3], sys.argv[4], Path(sys.argv[5]), sys.argv[6] == "locked"
iris_state.LOCK_TIMEOUT_SECONDS = 60
if not locked:
    memory_cli.state_lock = followup_cli.state_lock = lambda root: contextlib.nullcontext()

def wait(name):
    while not go.with_name(name).exists():
        time.sleep(0.005)

def slow_write(path, text):
    time.sleep(0.5)
    iris_state.atomic_write(path, text)

def overlapping_write(path, text):
    go.with_name(f"read-{index}").touch()
    wait("read-w0")
    wait("read-w1")
    if index == "w1":
        wait("wrote-w0")
    iris_state.atomic_write(path, text)
    go.with_name(f"wrote-{index}").touch()

memory_cli.atomic_write = followup_cli.atomic_write = slow_write if locked else overlapping_write
go.with_name(f"ready-{index}").touch()
wait(go.name)
if kind == "followup":
    followup_cli.update_followup(root, "add", due="2026-12-12", title=index)
elif kind == "memory":
    assert memory_cli.update_memory(root, "memory", [{"action": "add", "content": index}])["ok"]
else:
    memory_cli.propose_candidate(root, "user", index, "test", memory_cli.datetime.now())
"""

HOLDER = """
import sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import iris_state

with iris_state.state_lock(Path(sys.argv[2])):
    print("locked", flush=True)
    time.sleep(120)
"""

ADD_FOLLOWUP = ("add", "--trusted", "--due", "2026-12-12", "--title", "x")


class StateLockTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.tmp = Path(temporary.name).resolve()
        self.workspace = self.tmp / "workspace"
        shutil.copytree(REPO_ROOT / "templates", self.workspace)

    def snapshot(self) -> dict[str, bytes]:
        return {
            path.relative_to(self.workspace).as_posix(): path.read_bytes()
            for path in self.workspace.rglob("*") if path.is_file() and path.name != iris_state.LOCK_FILE
        }

    def run_main(self, module, *args: str) -> tuple[int, str]:
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            code = module.main(["--workspace", str(self.workspace), *args])
        return code, output.getvalue()

    def writes(self) -> list[tuple]:
        """Every write command of both CLIs, with the state each one needs."""
        candidate = lambda: memory_cli.propose_candidate(self.workspace, "user", "candidate", "s", memory_cli.datetime.now())["id"]
        followup = lambda: followup_cli.update_followup(self.workspace, "add", due="2026-12-12", title="t")["id"]
        memory_cli.update_memory(self.workspace, "memory", [{"action": "add", "content": "old"}])
        promoted, rejected = candidate(), memory_cli.propose_candidate(
            self.workspace, "memory", "other", "s", memory_cli.datetime.now())["id"]
        done, cancelled, moved = followup(), followup(), followup()
        return [
            (memory_cli, "propose", "--target", "user", "--content", "new"),
            (memory_cli, "apply", "--trusted", "--target", "user", "--content", "x"),
            (memory_cli, "apply", "--trusted", "--target", "memory", "--old-text", "old", "--content", "new"),
            (memory_cli, "apply", "--trusted", "--target", "user", "--operations", '[{"action":"add","content":"y"}]'),
            (memory_cli, "apply", "--trusted", "--id", promoted),
            (memory_cli, "reject", "--trusted", "--id", rejected),
            (memory_cli, "remove", "--trusted", "--target", "memory", "--old-text", "new"),
            (followup_cli, *ADD_FOLLOWUP),
            (followup_cli, "complete", "--trusted", "--id", done),
            (followup_cli, "cancel", "--trusted", "--id", cancelled),
            (followup_cli, "reschedule", "--trusted", "--id", moved, "--due", "2027-01-01"),
        ]

    def test_every_write_waits_for_the_lock_and_reads_do_not(self) -> None:
        commands = self.writes()
        before = self.snapshot()
        with iris_state.state_lock(self.workspace), mock.patch.object(iris_state, "LOCK_TIMEOUT_SECONDS", 0.1):
            for module, *args in commands:
                with self.subTest(module=module.__name__, args=args):
                    code, output = self.run_main(module, *args)
                    self.assertEqual(code, 1, msg=output)
                    self.assertIn("Nothing was changed", output)
                    self.assertEqual(self.snapshot(), before)
            for module in (memory_cli, followup_cli):
                self.assertEqual(self.run_main(module, "list")[0], 0)
        # The same commands succeed once it is free (they are listed in an order that keeps them valid).
        for module, *args in commands:
            with self.subTest(released=args):
                code, output = self.run_main(module, *args)
                self.assertEqual(code, 0, msg=output)

    def test_every_write_reads_and_replaces_state_while_holding_the_lock(self) -> None:
        commands = self.writes()
        seen: list[bool] = []

        def held() -> bool:
            try:
                with iris_state.state_lock(self.workspace, timeout=0):
                    return False
            except TimeoutError:
                return True

        def checked(function):
            def wrapper(*args):
                seen.append(held())
                return function(*args)
            return wrapper

        patches = [
            mock.patch.object(module, name, checked(getattr(module, name)))
            for module in (memory_cli, followup_cli) for name in ("read_text", "atomic_write")
        ]
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            for module, *args in commands:
                with self.subTest(module=module.__name__, args=args):
                    seen.clear()
                    self.assertEqual(self.run_main(module, *args)[0], 0)
                    self.assertGreaterEqual(len(seen), 2)
                    self.assertTrue(all(seen), msg=seen)
        self.assertFalse(held())

    def concurrent_writes(self, mode: str, kinds: list[str]) -> int:
        """Start the writers at once, require each to succeed, and return how many of their updates survived."""
        go = self.tmp / "go"
        processes = []
        for number, kind in enumerate(kinds):
            processes.append(subprocess.Popen(
                [sys.executable, "-c", WORKER, str(SCRIPTS), str(self.workspace), kind, f"w{number}", str(go), mode],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            ))
        try:
            deadline = time.monotonic() + 60
            while len(list(self.tmp.glob("ready-*"))) < len(kinds):
                self.assertLess(time.monotonic(), deadline, "workers did not start")
                time.sleep(0.01)
            go.touch()
            outputs = [process.communicate(timeout=90)[0] for process in processes]
        finally:
            for process in processes:
                if process.poll() is None:
                    process.kill()
                    process.communicate()
        codes = [process.returncode for process in processes]
        self.assertEqual(codes, [0] * len(kinds), msg=b"\n".join(outputs).decode("utf-8", "replace"))
        return (
            len(followup_cli.list_followups(self.workspace, memory_cli.datetime.now()))
            + len(memory_cli.memory_file(self.workspace, "memory")[2])
            + len(memory_cli.load_candidates(self.workspace)[2])
        )

    def test_concurrent_processes_lose_no_update(self) -> None:
        kinds = ["followup"] * 4 + ["memory"] * 3 + ["propose"] * 3
        self.assertEqual(self.concurrent_writes("locked", kinds), len(kinds))

    def test_concurrency_check_detects_a_missing_lock(self) -> None:
        self.assertEqual(self.concurrent_writes("unlocked", ["followup"] * 2), 1)

    def test_a_killed_holder_does_not_leave_a_stale_lock(self) -> None:
        holder = subprocess.Popen(
            [sys.executable, "-c", HOLDER, str(SCRIPTS), str(self.workspace)], stdout=subprocess.PIPE,
        )
        try:
            self.assertEqual(holder.stdout.readline().strip(), b"locked")
            with mock.patch.object(iris_state, "LOCK_TIMEOUT_SECONDS", 0.1):
                self.assertEqual(self.run_main(followup_cli, *ADD_FOLLOWUP)[0], 1)
        finally:
            holder.kill()
            holder.communicate()
        self.assertEqual(self.run_main(followup_cli, *ADD_FOLLOWUP)[0], 0)
        self.assertEqual((self.workspace / iris_state.LOCK_FILE).read_bytes(), b"")

    def test_refuses_a_linked_lock_file(self) -> None:
        outside = self.tmp / "outside"
        for target_exists in (True, False):
            with self.subTest(target_exists=target_exists):
                outside.unlink(missing_ok=True)
                if target_exists:
                    outside.write_bytes(b"keep")
                lock = self.workspace / iris_state.LOCK_FILE
                lock.unlink(missing_ok=True)
                try:
                    os.symlink(outside, lock)
                except OSError as exc:
                    if os.environ.get("CI"):
                        raise
                    self.skipTest(f"symbolic links are not available: {exc}")
                before = self.snapshot()
                code, output = self.run_main(followup_cli, *ADD_FOLLOWUP)
                self.assertEqual(code, 1)
                self.assertIn("symbolic link", output)
                self.assertEqual(self.snapshot(), before)
                self.assertEqual(outside.read_bytes() if outside.exists() else None, b"keep" if target_exists else None)


if __name__ == "__main__":
    unittest.main()
