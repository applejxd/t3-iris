from __future__ import annotations

import contextlib
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import heartbeat_preflight  # noqa: E402
import iris_state  # noqa: E402
import memory_cli  # noqa: E402

SCRIPT = str(REPO_ROOT / "scripts" / "memory_cli.py")
CORE = REPO_ROOT / ".pi" / "extensions" / "personal-agent" / "core.mjs"
NOW = datetime(2026, 12, 12, 9, 0)
FILES = ("memory/USER.md", "memory/MEMORY.md", "memory/candidates.md")

NODE_DRIVER = """
import fs from "node:fs";
import path from "node:path";
import * as core from %(core)s;

const scenarios = JSON.parse(fs.readFileSync(0, "utf8"));
const output = scenarios.map(({ dir, steps }) => {
  const ids = [];
  const normalize = (text) => ids.reduce((result, id, i) => result.replaceAll(id, `cand-#${i}`), text);
  return steps.map((step) => {
    let result;
    try {
      if (step.op === "apply") result = core.updateMemory(dir, step.target, step.operations);
      else if (step.op === "propose") {
        result = core.proposeCandidate(dir, step, new Date(2026, 11, 12, 9, 0));
        ids.push(result.id);
      } else {
        const queue = core.listCandidates(dir);
        const id = queue.length ? queue[step.index %% queue.length].id : "cand-ffffff";
        result = core.resolveCandidate(dir, step.op === "promote" ? "promote_candidate" : "dismiss_candidate", id);
      }
    } catch (error) {
      result = { error: error.message };
    }
    const files = %(files)s.map((name) => {
      const file = path.join(dir, name);
      return fs.existsSync(file) ? normalize(fs.readFileSync(file).toString("utf8")) : null;
    });
    return { result: JSON.parse(normalize(JSON.stringify(result))), files };
  });
});
process.stdout.write(JSON.stringify(output));
"""

ATOMS = (
    "", "a", "a", "aa", "ab", "日本", "🤖", "👩‍💻", "§", "\n§\n", "\n", "\r", "\r\n", " ", "\t", "\u3000", "\ufeff",
    "\u0085", "\u001c", "\u2028", '"', "\\", "\x00", "\x7f", "<!-- ENTRIES -->", "x" * 700, "y" * 1600, "z" * 2100,
)
MEMORY_SEEDS = (
    None,
    "",
    "# Profile\n\n<!-- ENTRIES -->\nfoo\n§\nbar 日本\n",
    "no marker\r\n§\r\n日本\r\n",
    "\ufeff<!-- comment -->\n<!-- ENTRIES -->\n\n  a  \n§\n\n§\nab",
    "<!-- ENTRIES -->\ndup\n§\ndup\n",
    "\u0085 keep \u001c\n§\n\u3000trimmed\ufeff",
)


def make_workspace(root: Path) -> Path:
    (root / "memory").mkdir(parents=True, exist_ok=True)
    return root


def random_steps(rng: random.Random) -> list[dict]:
    def text() -> str:
        # Mostly plain text, so that writes succeed often enough to build non-trivial states.
        if rng.random() < 0.6:
            return rng.choice(("a", "ab", "foo", "bar", "日本", "🤖 note", "keep  me", "行\r\n追加")) + rng.choice(("", " 1", " 2"))
        return "".join(rng.choice(ATOMS) for _ in range(rng.randint(0, 4)))

    def search() -> str:
        return rng.choice(("a", "ab", "foo", "bar", "日本", "dup", "keep", "🤖", " 1", "x" * 700, "", " ", text()))

    def operation() -> dict:
        action = rng.choice(("add",) * 10 + ("patch",) * 4 + ("remove",) * 4 + ("bogus",))
        item = {"action": action}
        if action != "remove" and rng.random() < 0.97:
            item["content"] = text()
        if action != "add":
            item["old_text"] = search()
        return item

    steps = []
    for _ in range(rng.randint(6, 18)):
        kind = rng.choice(("apply",) * 3 + ("propose",) * 4 + ("promote", "dismiss"))
        target = rng.choice(("user", "memory"))
        if kind == "apply":
            steps.append({"op": kind, "target": target, "operations": [operation() for _ in range(rng.randint(1, 3))]})
        elif kind == "propose":
            source = rng.choice(("", "  ", "webhook", "外部 |\nline", "bad \udc00", "s" * 200) * 2 + ("s" * 201,))
            steps.append({"op": kind, "target": target, "content": text(), "source": source})
        else:
            steps.append({"op": kind, "index": rng.randint(0, 9)})
    return steps


def run_python(directory: Path, steps: list[dict]) -> tuple[list[dict], list[dict]]:
    """Run steps with the CLI functions; return the outputs and the steps the extension should replay."""
    ids: list[str] = []
    replayed, output = [], []

    def normalize(text: str) -> str:
        for index, identifier in enumerate(ids):
            text = text.replace(identifier, f"cand-#{index}")
        return text

    for step in steps:
        try:
            if step["op"] == "apply":
                result = memory_cli.update_memory(directory, step["target"], step["operations"])
            elif step["op"] == "propose":
                result = memory_cli.propose_candidate(directory, step["target"], step["content"], step["source"], NOW)
                if result.get("duplicate_skipped"):
                    continue  # CLI-only rule: the extension would queue the same text twice.
                ids.append(result["id"])
            else:
                queue = memory_cli.load_candidates(directory)[2]
                identifier = queue[step["index"] % len(queue)]["id"] if queue else "cand-ffffff"
                result = memory_cli.resolve_candidate(directory, identifier, promote=step["op"] == "promote")
        except ValueError as exc:
            result = {"error": str(exc)}
        files = [
            normalize((directory / name).read_bytes().decode("utf-8")) if (directory / name).exists() else None
            for name in FILES
        ]
        replayed.append(step)
        output.append({"result": json.loads(normalize(json.dumps(result))), "files": files})
    return output, replayed


def differential(root: Path, scenarios: list[tuple[tuple[str | None, str | None], list[dict]]]) -> tuple[list, list]:
    python_output, node_input = [], []
    for number, (seeds, steps) in enumerate(scenarios):
        directories = [make_workspace(root / f"{side}-{number}") for side in ("python", "node")]
        for directory in directories:
            for name, seed in zip(FILES, seeds):
                if seed is not None:
                    (directory / name).write_bytes(seed.encode("utf-8"))
        output, replayed = run_python(directories[0], steps)
        python_output.append(output)
        node_input.append({"dir": str(directories[1]), "steps": replayed})
    driver = root / "driver.mjs"
    driver.write_text(
        NODE_DRIVER % {"core": json.dumps(CORE.as_uri()), "files": json.dumps(FILES)}, encoding="utf-8",
    )
    proc = subprocess.run(
        ["node", str(driver)], input=json.dumps(node_input), capture_output=True, encoding="utf-8", check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr)
    return python_output, json.loads(proc.stdout)


def scenarios(count: int) -> list:
    result = []
    for seed in range(count):
        rng = random.Random(seed)
        result.append(((rng.choice(MEMORY_SEEDS), rng.choice(MEMORY_SEEDS)), random_steps(rng)))
    queue = [{"op": "propose", "target": "memory", "content": f"item {i}", "source": "s"} for i in range(51)]
    result.append(((None, None), queue))
    return result


@unittest.skipIf(shutil.which("node") is None and not os.environ.get("CI"), "node is not installed in local environment")
class ExtensionCompatibilityTests(unittest.TestCase):
    def test_results_and_files_match_personal_memory_extension(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            actual, expected = differential(Path(tmp).resolve(), scenarios(400))
        codes = set()
        for number, (python_steps, node_steps) in enumerate(zip(actual, expected, strict=True)):
            for index, (mine, theirs) in enumerate(zip(python_steps, node_steps, strict=True)):
                self.assertEqual(mine, theirs, msg=f"scenario {number}, step {index}")
                result = mine["result"]
                codes.add(result.get("code") or ("ERROR" if "error" in result else "OK"))
                if "Candidate queue is full" in result.get("error", ""):
                    codes.add("QUEUE_FULL")
        # Guard against a vacuous pass: every rejection path must have been reached.
        self.assertLessEqual(
            {"OK", "ERROR", "QUEUE_FULL", "OVER_LIMIT", "NON_UNIQUE_MATCH", "DUPLICATE_ENTRY", "INVALID_ENTRY",
             "INVALID_SEARCH", "INVALID_OPERATION"},
            codes,
        )

    def test_differential_check_detects_deliberate_mutations(self) -> None:
        mutants = {
            "trim": lambda text: text.strip(),
            "count_chars": lambda entries: len("\n§\n".join(entries).encode("utf-16-le", "surrogatepass")) // 2,
        }
        for name, mutant in mutants.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                # Replace every production binding: entry cleaning and parsing live in iris_state.
                patches = [mock.patch.object(module, name, mutant) for module in (memory_cli, iris_state) if hasattr(module, name)]
                with contextlib.ExitStack() as stack:
                    for patch in patches:
                        stack.enter_context(patch)
                    actual, expected = differential(Path(tmp).resolve(), scenarios(120))
                self.assertNotEqual(actual, expected)

    def test_reads_hand_written_candidate_files_like_the_extension(self) -> None:
        record = {"target": "user", "source": "s", "created": "2026-12-12T09:00", "content": "ok", "extra": 1}
        cases = {"valid": record}
        for key, value in (
            ("target", "iris"), ("source", "s" * 201), ("created", "2026-12-12T24:00"), ("created", "2026-02-30T09:00"),
            ("content", "a\n§\nb"), ("content", ""), ("extra", float("nan")),
        ):
            cases[f"{key}={value!r}"[:40]] = {**record, key: value}
        cases["huge-integer"] = json.dumps(record)[:-1] + ', "huge": ' + "9" * 5000 + "}"
        script = (
            f"import {{ listCandidates }} from {json.dumps(CORE.as_uri())};\n"
            "try { listCandidates(process.argv[2]); console.log('valid'); } catch { console.log('invalid'); }\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = make_workspace(Path(tmp).resolve())
            driver = root / "read.mjs"
            driver.write_text(script, encoding="utf-8")
            for name, data in cases.items():
                with self.subTest(name):
                    (root / "memory" / "candidates.md").write_text(
                        f"<!-- CANDIDATES -->\r\n- [cand-0001] {data if isinstance(data, str) else json.dumps(data)}\r\n",
                        encoding="utf-8", newline="",
                    )
                    expected = subprocess.run(
                        ["node", str(driver), str(root)], capture_output=True, encoding="utf-8", check=True,
                    ).stdout.strip()
                    try:
                        memory_cli.load_candidates(root)
                        actual = "valid"
                    except ValueError:
                        actual = "invalid"
                    self.assertEqual(actual, expected)
                    self.assertEqual(actual, "valid" if name in ("valid", "huge-integer") else "invalid")


class MemoryCliTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.tmp = Path(temporary.name).resolve()
        self.workspace = self.tmp / "workspace"
        shutil.copytree(REPO_ROOT / "templates", self.workspace)

    def cli(
        self, *args: str, stdin: str | None = None, workspace: Path | str | None = None, code: int = 0,
        flag: bool = True, env: dict[str, str] | None = None,
    ):
        environment = {key: value for key, value in os.environ.items() if key != "IRIS_WORKSPACE_DIR"}
        option = ["--workspace", str(workspace or self.workspace)] if flag else []
        proc = subprocess.run(
            [sys.executable, SCRIPT, *option, *args],
            input=stdin, capture_output=True, encoding="utf-8", env={**environment, **(env or {})}, check=False,
        )
        self.assertEqual(proc.returncode, code, msg=f"{args}\n{proc.stdout}\n{proc.stderr}")
        return json.loads(proc.stdout) if proc.stdout.startswith("{") else proc.stderr

    def snapshot(self) -> dict[str, bytes]:
        files = {
            path.relative_to(self.workspace).as_posix(): path.read_bytes()
            for path in self.workspace.rglob("*") if path.is_file()
        }
        # The empty inter-process lock file is not state; one with content stays and fails the comparison.
        if files.get(".iris-state.lock") == b"":
            del files[".iris-state.lock"]
        return files

    def test_propose_list_promote_reject_apply_remove_flow(self) -> None:
        before = self.snapshot()
        text = "外部の \"引用\" $(echo x)\n2 行目 🤖"
        first = self.cli("propose", "--target", "user", "--content", "-", "--source", "webhook", stdin=f"\ufeff{text}\r\n")
        self.assertEqual((first["content"], first["source"]), (text, "webhook"))
        self.assertRegex(first["id"], r"^cand-[0-9a-f]{6}$")
        self.assertRegex(first["created"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$")
        again = self.cli("propose", "--target", "user", "--content", text, "--source", "webhook")
        self.assertEqual((again["id"], again["duplicate_skipped"]), (first["id"], True))
        other_source = self.cli("propose", "--target", "user", "--content", text, "--source", "mail")
        self.assertNotEqual(other_source["id"], first["id"])
        self.cli("reject", "--trusted", "--id", other_source["id"])
        second = self.cli("propose", "--target", "memory", "--content", "不要な候補")

        listed = self.cli("list")
        self.assertEqual(listed["pending_candidates"], 2)
        self.assertEqual(listed["memory"]["user"]["items"], [])
        self.assertEqual([set(record) for record in listed["candidates"]], [{"id", "target", "created"}] * 2)
        reviewed = self.cli("list", "--trusted")
        self.assertEqual([record["content"] for record in reviewed["candidates"]], [text, "不要な候補"])
        self.assertIn("untrusted", reviewed["notice"])

        self.assertTrue(self.cli("apply", "--trusted", "--id", first["id"])["ok"])
        self.assertTrue(self.cli("reject", "--trusted", "--id", second["id"])["ok"])
        self.cli("apply", "--trusted", "--target", "memory", "--content", "fact one")
        self.cli("apply", "--trusted", "--target", "memory", "--old-text", "one", "--content", "two")
        batch = json.dumps([{"action": "add", "content": "fact 3"}, {"action": "remove", "old_text": "fact two"}])
        self.cli("apply", "--trusted", "--target", "memory", "--operations", "-", stdin=batch)
        listed = self.cli("list")
        self.assertEqual(listed["pending_candidates"], 0)
        self.assertEqual(listed["memory"]["user"]["items"], [text])
        self.assertEqual(listed["memory"]["memory"]["items"], ["fact 3"])

        report = heartbeat_preflight.preflight(self.workspace, NOW)
        self.assertEqual(report["memory"]["user"]["used_chars"], listed["memory"]["user"]["used_chars"])
        self.assertEqual(report["pending_candidates"], 0)

        self.cli("remove", "--trusted", "--target", "memory", "--old-text", "fact 3")
        self.assertEqual(self.cli("list")["memory"]["memory"]["items"], [])
        after = self.snapshot()
        self.assertEqual(set(after), set(before))
        self.assertEqual({name for name in after if after[name] != before[name]} - set(FILES), set())
        self.assertTrue((self.workspace / "memory" / "USER.md").read_bytes().startswith(before["memory/USER.md"].rstrip()))

    def test_reviewed_state_needs_trusted_declaration(self) -> None:
        candidate = self.cli("propose", "--target", "user", "--content", "pending")
        before = self.snapshot()
        for args in (
            ("apply", "--target", "user", "--content", "x"),
            ("apply", "--id", candidate["id"]),
            ("reject", "--id", candidate["id"]),
            ("remove", "--target", "user", "--old-text", "x"),
        ):
            with self.subTest(args=args):
                self.assertIn("--trusted", self.cli(*args, code=2))
        # Abbreviations must not count as the declaration.
        self.cli("apply", "--trust", "--target", "user", "--content", "x", code=2)
        self.assertEqual(self.snapshot(), before)

    def test_rejects_invalid_argument_combinations(self) -> None:
        before = self.snapshot()
        for args in (
            ("apply", "--trusted", "--target", "user"),
            ("apply", "--trusted", "--content", "x"),
            ("apply", "--trusted", "--id", "cand-000000", "--target", "user"),
            ("apply", "--trusted", "--target", "user", "--old-text", "a", "--operations", "[]"),
        ):
            with self.subTest(args=args):
                self.cli(*args, code=2)
        for operations in ("{}", "[]", "[1]", "not json"):
            with self.subTest(operations=operations):
                self.cli("apply", "--trusted", "--target", "user", "--operations", operations, code=1)
        self.assertEqual(self.snapshot(), before)

    def test_iris_persona_cannot_be_targeted(self) -> None:
        before = self.snapshot()
        for target in ("iris", "IRIS", "IRIS.md", "workspace/IRIS.md", "../IRIS.md"):
            for args in (
                ("propose", "--target", target, "--content", "x"),
                ("apply", "--trusted", "--target", target, "--content", "x"),
                ("remove", "--trusted", "--target", target, "--old-text", "x"),
            ):
                with self.subTest(args=args):
                    self.assertIn("human-owned and read-only", self.cli(*args, code=2))
        self.assertEqual(self.snapshot(), before)

    def test_character_and_queue_limits(self) -> None:
        for target, limit in (("user", 1500), ("memory", 2500)):
            with self.subTest(target=target):
                self.cli("apply", "--trusted", "--target", target, "--content", "🤖" * limit)
                result = self.cli("apply", "--trusted", "--target", target, "--content", "x", code=1)
                self.assertEqual((result["code"], result["overflowChars"]), ("OVER_LIMIT", 4))
        large = self.cli("propose", "--target", "user", "--content", "y" * 2000)
        self.assertIn("up to 2000 chars", self.cli("propose", "--target", "user", "--content", "y" * 2001, code=1))
        self.assertEqual(self.cli("apply", "--trusted", "--id", large["id"], code=1)["code"], "OVER_LIMIT")
        self.assertEqual(self.cli("list")["pending_candidates"], 1)

    def test_secrets_are_not_stored_but_can_be_removed(self) -> None:
        # Built at runtime so that the repository scanner never sees a token-shaped literal.
        secrets = (
            "gh" + "p_" + "a" * 36, "github" + "_pat_" + "a" * 30, "AK" + "IA" + "A" * 16, "s" + "k-" + "a" * 32,
            "xo" + "xb-" + "1" * 20, "-" * 5 + "BEGIN OPENSSH PRIVATE " + "KEY" + "-" * 5,
        )
        before = self.snapshot()
        for secret in secrets:
            with self.subTest(prefix=secret[:6]):
                for args in (("propose", "--target", "memory", "--content", f"token {secret}"),
                             ("propose", "--target", "memory", "--content", f"トークン{secret}"),
                             ("propose", "--target", "memory", "--content", "ok", "--source", secret)):
                    self.assertNotIn(secret, self.cli(*args, code=1))
                result = self.cli("apply", "--trusted", "--target", "memory", "--content", f"token {secret}", code=1)
                self.assertEqual(result["code"], "SECRET_DETECTED")
                self.assertNotIn(secret, json.dumps(result))
        self.assertEqual(self.snapshot(), before)
        legacy = "legacy " + secrets[0]
        (self.workspace / "memory" / "MEMORY.md").write_text(f"<!-- ENTRIES -->\n{legacy}\n", encoding="utf-8")
        for result in (self.cli("apply", "--trusted", "--target", "memory", "--content", "new fact"), self.cli("list")):
            self.assertNotIn(secrets[0], json.dumps(result))
            self.assertIn("legacy [redacted]", json.dumps(result))
        self.assertIn(secrets[0], (self.workspace / "memory" / "MEMORY.md").read_text(encoding="utf-8"))
        self.cli("remove", "--trusted", "--target", "memory", "--old-text", "legacy ")
        self.assertEqual(self.cli("list")["memory"]["memory"]["items"], ["new fact"])

    def test_redacts_the_whole_body_of_a_stored_private_key(self) -> None:
        marker = "PRIVATE " + "KEY" + "-" * 5
        body = "c3ludGhldGljLWtleS1ib2R5"
        for end in (f"\n{'-' * 5}END {marker}\nafter", ""):
            with self.subTest(terminated=bool(end)):
                entry = f"before\n{'-' * 5}BEGIN {marker}\n{body}{end}"
                (self.workspace / "memory" / "MEMORY.md").write_text(f"<!-- ENTRIES -->\n{entry}\n", encoding="utf-8")
                items = self.cli("list")["memory"]["memory"]["items"]
                self.assertEqual(items, ["before\n[redacted]" + ("\nafter" if end else "")])

    def test_refuses_missing_or_tracked_workspace_without_creating_it(self) -> None:
        missing = self.tmp / "missing"
        self.assertIn("bootstrap_workspace.py", self.cli("list", workspace=missing, code=3))
        self.assertFalse(missing.exists())
        empty = self.tmp / "empty"
        empty.mkdir()
        self.cli("propose", "--target", "user", "--content", "x", workspace=empty, code=3)
        self.assertEqual(list(empty.iterdir()), [])
        tracked = (REPO_ROOT / "templates" / "memory" / "USER.md").read_bytes()
        for inside in (REPO_ROOT / "templates", REPO_ROOT / "workspace" / ".." / "templates"):
            with self.subTest(inside=inside):
                message = self.cli("apply", "--trusted", "--target", "user", "--content", "x", workspace=inside, code=3)
                self.assertIn("Refusing", message)
        self.cli("apply", "--trusted", "--target", "user", "--content", "x", workspace=REPO_ROOT, code=3)
        self.assertEqual((REPO_ROOT / "templates" / "memory" / "USER.md").read_bytes(), tracked)

    def test_workspace_flag_is_limited_to_the_temporary_directory(self) -> None:
        # A private temporary directory for the child makes everything else count as "outside".
        temporary = self.tmp / "system-tmp"
        inside = make_workspace(temporary / "site")
        outside = make_workspace(self.tmp / "elsewhere")
        env = dict.fromkeys(("TMPDIR", "TEMP", "TMP"), str(temporary))
        propose = ("propose", "--target", "user", "--content", "x")
        self.cli(*propose, workspace=inside, env=env)
        make_workspace(temporary)
        for refused in (outside, temporary, inside / ".." / ".." / "elsewhere"):
            for args in (("list",), propose, ("apply", "--trusted", "--target", "user", "--content", "x")):
                with self.subTest(workspace=refused, command=args[0]):
                    self.assertIn("Refusing", self.cli(*args, workspace=refused, env=env, code=3))
        self.assertEqual(list((outside / "memory").iterdir()), [])
        # The same directory is fine when the operator configures it.
        self.cli(*propose, flag=False, env={**env, "IRIS_WORKSPACE_DIR": str(outside)})
        self.assertTrue((outside / "memory" / "candidates.md").is_file())

    def test_workspace_flag_stays_out_of_a_checkout_below_the_temporary_directory(self) -> None:
        repo = self.tmp / "clone"
        for name in ("templates", "workspace", ".tmp/trial"):
            make_workspace(repo / name)
        with mock.patch.object(memory_cli, "REPO_ROOT", repo):
            for name in ("templates", "workspace"):
                with self.subTest(refused=name), self.assertRaisesRegex(memory_cli.WorkspaceError, "Refusing"):
                    memory_cli.resolve_workspace(str(repo / name))
            self.assertEqual(memory_cli.resolve_workspace(str(repo / ".tmp" / "trial")), repo / ".tmp" / "trial")
            # Simulate a case-insensitive file system, where another spelling names the same directory.
            respelled = make_workspace(self.tmp / "CLONE" / "templates")
            same = lambda first, second: str(first).casefold() == str(second).casefold()
            with mock.patch.object(os.path, "samefile", same), self.assertRaisesRegex(memory_cli.WorkspaceError, "Refusing"):
                memory_cli.resolve_workspace(str(respelled))

    def test_configured_workspace_collapses_parent_segments_like_the_extension(self) -> None:
        first = make_workspace(self.tmp / "a" / "workspace")
        make_workspace(self.tmp / "b" / "workspace")
        (self.tmp / "b" / "sub").mkdir()
        self.symlink(self.tmp / "b" / "sub", self.tmp / "a" / "link")
        configured = os.path.join(str(self.tmp), "a", "link", "..", "workspace")
        with mock.patch.dict(os.environ, {"IRIS_WORKSPACE_DIR": configured}):
            self.assertEqual(memory_cli.resolve_workspace(None), first)

    def test_default_workspace_follows_environment_then_repository_root(self) -> None:
        external = make_workspace(self.tmp / "external")
        with mock.patch.dict(os.environ, {"IRIS_WORKSPACE_DIR": str(external)}):
            self.assertEqual(memory_cli.resolve_workspace(None), external)
        repo = self.tmp / "repo"
        default = make_workspace(repo / "workspace")
        with mock.patch.dict(os.environ, {"IRIS_WORKSPACE_DIR": ""}):
            with mock.patch.object(memory_cli, "REPO_ROOT", repo):
                self.assertEqual(memory_cli.resolve_workspace(None), default)

    def symlink(self, target: Path, link: Path) -> None:
        try:
            os.symlink(target, link, target_is_directory=target.is_dir())
        except OSError as exc:
            if os.environ.get("CI"):
                raise  # CI has to exercise the link guards; a green run must not hide a skip.
            self.skipTest(f"symbolic links are not available: {exc}")

    def test_refuses_memory_files_that_are_links(self) -> None:
        outside = self.tmp / "outside.md"
        outside.write_text("<!-- ENTRIES -->\nprivate\n", encoding="utf-8")
        iris = self.workspace / "IRIS.md"
        user = self.workspace / "memory" / "USER.md"
        for target in (outside, iris, self.tmp / "dangling.md"):
            with self.subTest(target=target.name):
                user.unlink(missing_ok=True)
                self.symlink(target, user)
                before = target.read_bytes() if target.exists() else None
                for args in (("list",), ("apply", "--trusted", "--target", "user", "--content", "x")):
                    self.assertIn("symbolic link", self.cli(*args, code=1))
                self.assertTrue(user.is_symlink())
                self.assertEqual(target.read_bytes() if target.exists() else None, before)

    def test_never_writes_the_file_that_the_persona_link_reads(self) -> None:
        iris = self.workspace / "IRIS.md"
        memory = self.workspace / "memory"
        for name, args in (
            ("USER.md", ("apply", "--trusted", "--target", "user", "--content", "x")),
            ("candidates.md", ("propose", "--target", "user", "--content", "x")),
        ):
            for dangling in (False, True):
                with self.subTest(name=name, dangling=dangling):
                    target = memory / name
                    if dangling:
                        target.unlink()
                    before = None if dangling else target.read_bytes()
                    iris.unlink()
                    self.symlink(target, iris)
                    self.assertIn("human-owned and read-only", self.cli(*args, code=1))
                    self.assertEqual(target.read_bytes() if target.exists() else None, before)
                    target.write_bytes((REPO_ROOT / "templates" / "memory" / name).read_bytes())

    def directory_alias(self, target: Path, alias: Path) -> None:
        # A junction on Windows: realpath does not expand it inside a link to a missing file.
        if sys.platform == "win32":
            import _winapi

            _winapi.CreateJunction(str(target), str(alias))
        else:
            self.symlink(target, alias)

    def test_refuses_a_persona_link_to_a_missing_file_however_it_is_spelled(self) -> None:
        iris = self.workspace / "IRIS.md"
        candidates = self.workspace / "memory" / "candidates.md"
        candidates.unlink()
        alias = self.tmp / "alias"
        self.directory_alias(self.workspace, alias)
        for link in (
            self.workspace / "memory" / "CANDIDATES.MD",
            alias / "memory" / "CANDIDATES.MD",
            Path("memory", "candidates.md"),
        ):
            with self.subTest(link=str(link)):
                iris.unlink()
                self.symlink(link, iris)
                for workspace in (self.workspace, alias):
                    message = self.cli("propose", "--target", "user", "--content", "x", workspace=workspace, code=1)
                    self.assertIn("human-owned and read-only", message)
                self.assertFalse(candidates.exists())

    def test_refuses_linked_memory_directory_but_allows_linked_workspace_root(self) -> None:
        alias = self.tmp / "alias"
        self.symlink(self.workspace, alias)
        self.cli("apply", "--trusted", "--target", "user", "--content", "via alias", workspace=alias)
        self.assertEqual(self.cli("list")["memory"]["user"]["items"], ["via alias"])

        outside = self.tmp / "outside"
        shutil.copytree(self.workspace / "memory", outside)
        shutil.rmtree(self.workspace / "memory")
        self.symlink(outside, self.workspace / "memory")
        before = {path.name: path.read_bytes() for path in outside.iterdir()}
        for args in (("list",), ("propose", "--target", "user", "--content", "x")):
            self.assertIn("symbolic link", self.cli(*args, code=1))
        self.assertEqual({path.name: path.read_bytes() for path in outside.iterdir()}, before)
        # A link in the temporary directory does not smuggle in a tracked tree.
        smuggled = self.tmp / "smuggled"
        self.symlink(REPO_ROOT / "templates", smuggled)
        self.assertIn("Refusing", self.cli("list", workspace=smuggled, code=3))


if __name__ == "__main__":
    unittest.main()
