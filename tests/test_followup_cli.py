from __future__ import annotations

import contextlib
import io
import itertools
import json
import os
import random
import re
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

import followup_cli  # noqa: E402
import heartbeat_preflight  # noqa: E402
import iris_state  # noqa: E402
import memory_cli  # noqa: E402

SCRIPT = str(REPO_ROOT / "scripts" / "followup_cli.py")
CORE = REPO_ROOT / ".pi" / "extensions" / "personal-agent" / "core.mjs"
NOW = datetime(2026, 12, 12, 9, 0)
LEDGER = "ops/followups.md"
# Messages both implementations word identically; anything else only has to be rejected by both.
SHARED_ERRORS = (
    "Invalid follow-up ledger fence.", followup_cli.DUE_REASON, "A follow-up needs a title.",
    "Open follow-up not found.",
)

NODE_DRIVER = """
import fs from "node:fs";
import path from "node:path";
import * as core from %(core)s;

const shared = %(shared)s;
const scenarios = JSON.parse(fs.readFileSync(0, "utf8"));
const now = new Date(2026, 11, 12, 9, 0);
const output = scenarios.map(({ dir, steps }) => {
  const ids = [];
  const normalize = (text) => ids.reduce((result, id, i) => result.replaceAll(id, `fu-#${i}`), text);
  return steps.map(({ index, ...step }) => {
    let result;
    try {
      if (step.action === "list") result = core.listFollowups(dir, step, now);
      else {
        let id;
        if (index !== undefined) {
          let records = [];
          try { records = core.listFollowups(dir, { includeCompleted: true }, now); } catch {}
          id = records.length ? records[index %% records.length].id : "fu-ffffff";
        }
        result = core.updateFollowup(dir, { ...step, id });
        if (step.action === "add") ids.push(result.id);
      }
    } catch (error) {
      result = { error: shared.includes(error.message) ? error.message : "rejected" };
    }
    const file = path.join(dir, %(ledger)s);
    return {
      result: JSON.parse(normalize(JSON.stringify(result))),
      file: fs.existsSync(file) ? normalize(fs.readFileSync(file).toString("utf8")) : null,
    };
  });
});
process.stdout.write(JSON.stringify(output));
"""

ATOMS = (
    "", "a", "日本", "🤖", "👩‍💻", "\n", "\r", "\r\n", " ", "\t", "\u3000", "\ufeff", "\u0085", "\u001c", "\u2028",
    "\udc00", '"', "\\", "\x00", "\x7f", "|", "```", "<!-- FOLLOWUPS_JSONL -->",
)
DUES = (
    "2026-12-12", "2026-12-12 09:00", "2026-12-12 09:01", "2026-12-11 23:59", "2027-01-01", "2028-02-29",
    "2026-02-29", "2026-12-12 24:00", "2026-12-12 09:60", "0000-01-01", "2026-13-01", "2026-12-12T09:00",
    "2026-12-12 09:00:00", "2026-1-2", " 2026-12-12", "2026-12-12\n", "２０２６-12-12", "",
)


def record(**changes) -> str:
    data = {"id": "fu-000001", "status": "open", "due": "2026-12-12", "title": "legacy 🤖"}
    return json.dumps({**data, **changes}, ensure_ascii=False)


def ledger(*lines: str, header: str = "# Follow-ups\n\n<!-- FOLLOWUPS_JSONL -->\n\n", newline: str = "\n") -> str:
    return (header + "".join(f"{line}\n" for line in ("```jsonl", *lines, "```"))).replace("\n", newline)


VALID_LEDGERS = (
    None,
    "",
    (REPO_ROOT / "templates" / "ops" / "followups.md").read_text(encoding="utf-8"),
    ledger(record(), record(id="fu-7", status="done"), record(id="fu-abcdef", status="cancelled", due="2026-12-12 09:00")),
    ledger(record(extra=1, thread_link="[t](t3-thread://x)", note="a\nb"), "", "  ", record(id="fu-2"), newline="\r\n"),
    ledger(record(), header="\ufeff<!-- comment -->\n<!-- FOLLOWUPS_JSONL -->\n"),
    ledger(record(), header=""),
    # JSON.parse takes any integer; Python must not apply its int-from-string limit to an unused field.
    ledger(record()[:-1] + ', "extra": ' + "9" * 5000 + "}"),
    "<!-- FOLLOWUPS_JSONL -->\n\n\u3000\ufeff\n",
)
BROKEN_LEDGERS = {
    "no-fence": "<!-- FOLLOWUPS_JSONL -->\nnot-fenced\n",
    "open-fence": "<!-- FOLLOWUPS_JSONL -->\n```jsonl\n",
    "trailing-text": ledger(record()) + "tail\n",
    "bad-json": ledger("{bad"),
    "null": ledger("null"),
    "array": ledger("[]"),
    "number": ledger("1"),
    "nan": ledger(record()[:-1] + ', "extra": NaN}'),
    "duplicate-id": ledger(record(), record()),
    "bad-id": ledger(record(id="fu-ABCDEF")),
    "long-id": ledger(record(id="fu-1234567")),
    "id-newline": ledger(record(id="fu-000001\n")),
    "status": ledger(record(status="closed")),
    "due": ledger(record(due="2026-02-30")),
    "hour-24": ledger(record(due="2026-12-12 24:00")),
    "year-0": ledger(record(due="0000-01-01")),
    "blank-title": ledger(record(title="\ufeff\u3000")),
    "missing-title": ledger('{"id":"fu-1","status":"open","due":"2026-12-12"}'),
    "null-note": ledger(record(note=None)),
    "number-link": ledger(record(thread_link=1)),
}


def random_steps(rng: random.Random) -> list[dict]:
    def text() -> str:
        if rng.random() < 0.6:
            return rng.choice(("task", "日本 🤖", "  padded  ", "行\r\n追加", "[x](t3-thread://y)"))
        return "".join(rng.choice(ATOMS) for _ in range(rng.randint(0, 4)))

    def due() -> str:
        return rng.choice(DUES[:6] if rng.random() < 0.8 else DUES)

    steps = []
    for _ in range(rng.randint(6, 16)):
        action = rng.choice(("add",) * 5 + ("complete", "cancel") + ("reschedule",) * 2 + ("list",) * 3)
        step: dict = {"action": action}
        if action == "list":
            step.update(includeCompleted=rng.random() < 0.5, dueOnly=rng.random() < 0.5)
        elif action == "add":
            step.update(due=due(), title=text())
            for key in ("thread_link", "note"):
                if rng.random() < 0.6:
                    step[key] = text()
        else:
            step["index"] = rng.randint(0, 9)
            if action == "reschedule":
                step["due"] = due()
                if rng.random() < 0.6:
                    step["note"] = text()
        steps.append(step)
    return steps


def scenarios(count: int) -> list:
    result = []
    for seed in range(count):
        rng = random.Random(seed)
        result.append((VALID_LEDGERS[seed % len(VALID_LEDGERS)], random_steps(rng)))
    probe = [
        {"action": "list", "includeCompleted": True, "dueOnly": False},
        {"action": "add", "due": "2026-12-12", "title": "x"},
        {"action": "complete", "index": 0},
    ]
    result += [(broken, probe) for broken in BROKEN_LEDGERS.values()]
    return result


def run_python(directory: Path, steps: list[dict]) -> list[dict]:
    ids: list[str] = []
    output = []

    def normalize(text: str) -> str:
        for index, identifier in enumerate(ids):
            text = text.replace(identifier, f"fu-#{index}")
        return text

    for step in steps:
        try:
            if step["action"] == "list":
                result = followup_cli.list_followups(
                    directory, NOW, include_completed=step["includeCompleted"], due_only=step["dueOnly"],
                )
            else:
                identifier = None
                if "index" in step:
                    try:
                        records = followup_cli.load_followups(directory)[2]
                    except ValueError:
                        records = []
                    identifier = records[step["index"] % len(records)]["id"] if records else "fu-ffffff"
                result = followup_cli.update_followup(
                    directory, step["action"], identifier=identifier,
                    **{key: step.get(key) for key in ("due", "title", "thread_link", "note")},
                )
                if step["action"] == "add":
                    ids.append(result["id"])
        except ValueError as exc:
            result = {"error": str(exc) if str(exc) in SHARED_ERRORS else "rejected"}
        path = directory / LEDGER
        output.append({
            "result": json.loads(normalize(json.dumps(result))),
            "file": normalize(path.read_bytes().decode("utf-8")) if path.exists() else None,
        })
    return output


PARSE_DRIVER = """
import fs from "node:fs";
import path from "node:path";
import * as core from %(core)s;

const { dir, cwd, lines, values } = JSON.parse(fs.readFileSync(0, "utf8"));
const parsed = lines.map((line) => {
  fs.writeFileSync(path.join(dir, %(ledger)s), `<!-- FOLLOWUPS_JSONL -->\\n\\`\\`\\`jsonl\\n${line}\\n\\`\\`\\`\\n`);
  try { return core.listFollowups(dir, { includeCompleted: true }); } catch { return "rejected"; }
});
const roots = values.map((value) => core.resolveWorkspaceDir(cwd, { IRIS_WORKSPACE_DIR: value }));
process.stdout.write(JSON.stringify({ parsed, roots }));
"""

# A valid record whose ignored field takes the value under test.
PREFIX = '{"id":"fu-000001","status":"open","due":"2026-12-12","title":"t","extra":'
# Every string up to three characters over the JSON-significant alphabet, then tokens where parsers differ.
VALUE_ALPHABET = ("0", "1", "-", ".", "e", '"', "\\", "[", "]", "{", "}", ":", ",", " ")
VALUE_TOKENS = (
    "NaN", "Infinity", "-Infinity", "true", "false", "null", "nul", "True", "1e400", "-1E+400", "-0", "01", "1.", ".5",
    "+1", "0x1", "1_000", "[" * 500 + "]" * 500, "１", "9" * 5000, "-" + "9" * 5000, "9" * 5000 + ".5", '"\\u0000"', '"\\udc00"',
    '"\\u+123"', '"\\u 123"', '"\\u12"', '"\\x41"', '"\\/"', '"\x01"', '"\t"', '"\u2028"', "\x0b1", "\x0c1", "\u00a01",
    "\ufeff1", "1\t", "[" * 50 + "]" * 50, '{"a":{"b":[]}}', '{"a":1,"a":2}', "[1,]", '{"a":1,}', "'a'", "/**/1",
    '1,"id":"fu-2"', '1,"title":" "', '1,"__proto__":1', '1}{"a":1',
)


def parse_lines() -> list[str]:
    values = [
        "".join(parts) for length in range(4) for parts in itertools.product(VALUE_ALPHABET, repeat=length)
    ] + list(VALUE_TOKENS)
    lines = [PREFIX + value + "}" for value in values]
    # Seeded single and double edits of a whole record, outside the ignored field too.
    base = record(thread_link="l", note="n\\u3042")
    alphabet = [*VALUE_ALPHABET, "a", "u", "\t", "\u3000", "\ufeff", "\x00"]
    rng = random.Random(0)
    for _ in range(3000):
        line = base
        for _ in range(rng.randint(1, 2)):
            at = rng.randrange(len(line) + 1)
            line = line[:at] + rng.choice(("", *alphabet)) + line[at + rng.randint(0, 1):]
        lines.append(line)
    return lines


def workspace_values() -> list[str]:
    """IRIS_WORKSPACE_DIR values around every character that either language may treat as whitespace."""
    spaces = sorted(
        {chr(code) for code in range(0x10000) if chr(code).isspace()} | set(iris_state.JS_WHITESPACE)
        | {"\u180e", "\u200b", "\u2060"}
    )
    values = ["", "site", "a/../site", "site/.", "./a/b/../../site"]
    for space in spaces:
        values += [space, space + "site", "site" + space, space + "a/../site" + space, "a" + space + "b/site"]
    return values


def differential(root: Path, cases: list) -> tuple[list, list]:
    python_output, node_input = [], []
    for number, (seed, steps) in enumerate(cases):
        directories = [root / f"{side}-{number}" for side in ("python", "node")]
        for directory in directories:
            (directory / "ops").mkdir(parents=True)
            if seed is not None:
                (directory / LEDGER).write_bytes(seed.encode("utf-8"))
        python_output.append(run_python(directories[0], steps))
        node_input.append({"dir": str(directories[1]), "steps": steps})
    driver = root / "driver.mjs"
    driver.write_text(
        NODE_DRIVER % {"core": json.dumps(CORE.as_uri()), "shared": json.dumps(SHARED_ERRORS), "ledger": json.dumps(LEDGER)},
        encoding="utf-8",
    )
    proc = subprocess.run(
        ["node", str(driver)], input=json.dumps(node_input), capture_output=True, encoding="utf-8", check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr)
    return python_output, json.loads(proc.stdout)


@unittest.skipIf(shutil.which("node") is None and not os.environ.get("CI"), "node is not installed in local environment")
class ExtensionCompatibilityTests(unittest.TestCase):
    def test_results_and_ledgers_match_personal_followup_extension(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            actual, expected = differential(Path(tmp).resolve(), scenarios(300))
        reached = set()
        for number, (python_steps, node_steps) in enumerate(zip(actual, expected, strict=True)):
            for index, (mine, theirs) in enumerate(zip(python_steps, node_steps, strict=True)):
                self.assertEqual(mine, theirs, msg=f"scenario {number}, step {index}")
                result = mine["result"]
                if isinstance(result, dict):
                    reached.add(result.get("error") or result["status"])
                elif result:
                    reached.add("listed")
        # Guard against a vacuous pass: every outcome must have been reached.
        self.assertEqual(reached, {"open", "done", "cancelled", "listed", "rejected", *SHARED_ERRORS})

    def parse_and_resolve(self, root: Path, lines: list[str], values: list[str]) -> dict:
        (root / "ops").mkdir(exist_ok=True)
        driver = root / "parse.mjs"
        driver.write_text(PARSE_DRIVER % {"core": json.dumps(CORE.as_uri()), "ledger": json.dumps(LEDGER)}, encoding="utf-8")
        proc = subprocess.run(
            ["node", str(driver)], input=json.dumps({"dir": str(root), "cwd": str(root), "lines": lines, "values": values}),
            capture_output=True, encoding="utf-8", check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        return json.loads(proc.stdout)

    def python_parse(self, line: str):
        text = f"<!-- FOLLOWUPS_JSONL -->\n```jsonl\n{line}\n```\n"
        try:
            return iris_state.parse_followups(iris_state.normalize_newlines(text))[1]
        except ValueError:
            return "rejected"

    def test_record_acceptance_matches_the_extension(self) -> None:
        lines = parse_lines()
        with tempfile.TemporaryDirectory() as tmp:
            expected = self.parse_and_resolve(Path(tmp).resolve(), lines, [])["parsed"]
        for line, theirs in zip(lines, expected, strict=True):
            mine = self.python_parse(line)
            if mine != theirs:
                self.fail(f"{line[:200]!r}: Python {mine!r} != extension {theirs!r}")
        # Both verdicts must occur often, or the comparison proves little.
        rejected = expected.count("rejected")
        self.assertGreater(min(rejected, len(expected) - rejected), 100)

    def test_configured_workspace_is_the_directory_the_extension_uses(self) -> None:
        values = workspace_values()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            expected = self.parse_and_resolve(root, [], values)["roots"]
            previous = os.getcwd()
            os.chdir(root)
            try:
                for value, theirs in zip(values, expected, strict=True):
                    with mock.patch.dict(os.environ, {"IRIS_WORKSPACE_DIR": value}):
                        mine = iris_state.configured_workspace() or root / "workspace"
                    self.assertEqual(
                        os.path.normcase(mine), os.path.normcase(os.path.realpath(theirs)), msg=ascii(value),
                    )
            finally:
                os.chdir(previous)

    def test_differential_check_detects_deliberate_mutations(self) -> None:
        mutants = {
            "valid_due": lambda due: isinstance(due, str) and bool(iris_state.DUE_PATTERN.fullmatch(due)),
            "clean_entry": lambda text: text.strip(),
            "is_due": lambda item, now: item["status"] == "open" and item["due"] < now,
            "json_stringify": lambda value: json.dumps(value, ensure_ascii=False),
        }
        for name, mutant in mutants.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                with mock.patch.object(followup_cli, name, mutant):
                    actual, expected = differential(Path(tmp).resolve(), scenarios(80))
                self.assertNotEqual(actual, expected)


class FollowupCliTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.tmp = Path(temporary.name).resolve()
        self.workspace = self.tmp / "workspace"
        shutil.copytree(REPO_ROOT / "templates", self.workspace)
        self.ledger = self.workspace / "ops" / "followups.md"

    def cli(
        self, *args: str, workspace: Path | str | None = None, code: int = 0, flag: bool = True,
        env: dict[str, str] | None = None,
    ):
        environment = {key: value for key, value in os.environ.items() if key != "IRIS_WORKSPACE_DIR"}
        option = ["--workspace", str(workspace or self.workspace)] if flag else []
        proc = subprocess.run(
            [sys.executable, SCRIPT, *option, *args],
            capture_output=True, encoding="utf-8", env={**environment, **(env or {})}, check=False,
        )
        self.assertEqual(proc.returncode, code, msg=f"{args}\n{proc.stdout}\n{proc.stderr}")
        return json.loads(proc.stdout) if proc.stdout.startswith("{") else proc.stderr

    def listed(self, *args: str) -> list[dict]:
        return self.cli("list", *args)["followups"]

    def test_add_list_reschedule_complete_cancel_flow(self) -> None:
        past = self.cli("add", "--trusted", "--due", "2000-01-01", "--title", " 返信する 🤖 ", "--note", "a\nb",
                        "--thread-link", "[t](t3-thread://example)")
        future = self.cli("add", "--trusted", "--due", "9999-12-31 23:59", "--title", "いつか")
        self.assertRegex(past["id"], r"^fu-[0-9a-f]{6}$")
        self.assertEqual(
            (past["status"], past["title"], past["note"], past["thread_link"]),
            ("open", "返信する 🤖", "a\nb", "[t](t3-thread://example)"),
        )
        self.assertEqual(self.listed(), [past, future])
        self.assertEqual(self.listed("--due-only"), [past])
        self.assertEqual(heartbeat_preflight.preflight(self.workspace, NOW)["due_followups"], [past])

        moved = self.cli("reschedule", "--trusted", "--id", past["id"], "--due", "9999-01-01")
        self.assertEqual((moved["due"], moved["note"]), ("9999-01-01", "a\nb"))
        self.assertEqual(self.listed("--due-only"), [])
        self.assertEqual(
            self.cli("reschedule", "--trusted", "--id", past["id"], "--due", "9999-01-02", "--note", "")["note"], "",
        )
        self.assertEqual(self.cli("complete", "--trusted", "--id", past["id"])["status"], "done")
        self.assertEqual(self.cli("cancel", "--trusted", "--id", future["id"])["status"], "cancelled")
        self.assertEqual(self.listed(), [])
        self.assertEqual([item["status"] for item in self.listed("--include-completed")], ["done", "cancelled"])
        self.assertTrue(self.ledger.read_bytes().startswith(
            (REPO_ROOT / "templates" / "ops" / "followups.md").read_bytes().split(b"```jsonl")[0].rstrip(),
        ))

    def test_only_open_items_change_state(self) -> None:
        for status in ("open", "done", "cancelled"):
            for action, becomes in (("complete", "done"), ("cancel", "cancelled"), ("reschedule", "open")):
                with self.subTest(status=status, action=action):
                    self.ledger.write_text(ledger(record(status=status)), encoding="utf-8")
                    before = self.ledger.read_bytes()
                    due = "2027-01-01" if action == "reschedule" else None
                    if status == "open":
                        result = followup_cli.update_followup(self.workspace, action, identifier="fu-000001", due=due)
                        self.assertEqual((result["status"], followup_cli.load_followups(self.workspace)[2]), (becomes, [result]))
                    else:
                        with self.assertRaisesRegex(ValueError, "Open follow-up not found"):
                            followup_cli.update_followup(self.workspace, action, identifier="fu-000001", due=due)
                        self.assertEqual(self.ledger.read_bytes(), before)
        before = self.ledger.read_bytes()
        with self.assertRaisesRegex(ValueError, "Open follow-up not found"):
            followup_cli.update_followup(self.workspace, "complete", identifier="fu-999999")
        self.ledger.write_text(ledger(record()), encoding="utf-8")
        before = self.ledger.read_bytes()
        with self.assertRaisesRegex(ValueError, "Invalid follow-up action"):
            followup_cli.update_followup(self.workspace, "reopen", identifier="fu-000001")
        self.assertEqual(self.ledger.read_bytes(), before)

    def test_mutations_need_trusted_declaration(self) -> None:
        self.ledger.write_text(ledger(record()), encoding="utf-8")
        before = self.ledger.read_bytes()
        for args in (
            ("add", "--due", "2026-12-12", "--title", "x"),
            ("complete", "--id", "fu-000001"),
            ("cancel", "--id", "fu-000001"),
            ("reschedule", "--id", "fu-000001", "--due", "2027-01-01"),
        ):
            with self.subTest(args=args):
                self.assertIn("--trusted", self.cli(*args, code=2))
        # Abbreviations must not count as the declaration.
        self.cli("complete", "--trust", "--id", "fu-000001", code=2)
        self.assertEqual(len(self.listed()), 1)
        self.assertEqual(self.ledger.read_bytes(), before)

    def test_rejects_invalid_arguments(self) -> None:
        self.ledger.write_text(ledger(record()), encoding="utf-8")
        before = self.ledger.read_bytes()
        for args in (
            ("add", "--trusted", "--title", "x"),
            ("add", "--trusted", "--due", "2026-12-12"),
            ("complete", "--trusted"),
            ("reschedule", "--trusted", "--id", "fu-000001"),
            ("done", "--trusted", "--id", "fu-000001"),
            ("update", "--trusted", "--id", "fu-000001"),
        ):
            with self.subTest(args=args):
                self.cli(*args, code=2)
        for args, message in (
            (("add", "--trusted", "--due", "2026-02-29", "--title", "x"), "Invalid due date"),
            (("add", "--trusted", "--due", "2026-12-12", "--title", " \u3000"), "needs a title"),
            (("reschedule", "--trusted", "--id", "fu-000001", "--due", "2026-12-12 24:00"), "Invalid due date"),
            (("complete", "--trusted", "--id", "fu-999999"), "Open follow-up not found"),
        ):
            with self.subTest(args=args):
                self.assertIn(message, self.cli(*args, code=1))
        self.assertEqual(self.ledger.read_bytes(), before)

    def test_broken_ledgers_are_rejected_and_left_alone(self) -> None:
        broken = {name: text.encode("utf-8") for name, text in BROKEN_LEDGERS.items()}
        broken["not-utf-8"] = ledger(record()).encode("utf-8") + b"\xff"
        broken["deep"] = ledger("[" * 100_000).encode("utf-8")
        for name, data in broken.items():
            with self.subTest(name):
                self.ledger.write_bytes(data)
                self.assertTrue(self.cli("list", code=1).startswith("error:"))
                self.assertTrue(self.cli("add", "--trusted", "--due", "2026-12-12", "--title", "x", code=1).startswith("error:"))
                self.assertEqual(self.ledger.read_bytes(), data)
                with self.assertRaises(ValueError):
                    heartbeat_preflight.preflight(self.workspace, NOW)

    def test_a_parser_that_gives_up_is_a_rejection_and_changes_nothing(self) -> None:
        # The depth at which json raises RecursionError varies by platform, so raise it directly.
        def run(module, *args: str) -> int:
            with contextlib.redirect_stderr(io.StringIO()) as errors:
                code = module.main(["--workspace", str(self.workspace), *args])
            self.assertIn("nested too deeply", errors.getvalue())
            return code

        candidates = self.workspace / "memory" / "candidates.md"
        self.ledger.write_text(ledger(record()), encoding="utf-8")
        before = (self.ledger.read_bytes(), candidates.read_bytes())
        with mock.patch.object(iris_state.json, "loads", side_effect=RecursionError):
            self.assertEqual(run(followup_cli, "list"), 1)
            self.assertEqual(run(followup_cli, "add", "--trusted", "--due", "2026-12-12", "--title", "x"), 1)
            with self.assertRaisesRegex(ValueError, "nested too deeply"):
                heartbeat_preflight.preflight(self.workspace, NOW)
        self.assertEqual((self.ledger.read_bytes(), candidates.read_bytes()), before)
        candidates.write_text(
            '<!-- CANDIDATES -->\n- [cand-0001] {"target":"user","source":"s","created":"2026-12-12T09:00","content":"c"}\n',
            encoding="utf-8",
        )
        before = (self.ledger.read_bytes(), candidates.read_bytes())
        with mock.patch.object(iris_state.json, "loads", side_effect=RecursionError):
            self.assertEqual(run(memory_cli, "list"), 1)
            self.assertEqual(run(memory_cli, "propose", "--target", "user", "--content", "x"), 1)
        self.assertEqual((self.ledger.read_bytes(), candidates.read_bytes()), before)

    def test_missing_ledger_is_created_but_directories_are_not(self) -> None:
        self.ledger.unlink()
        self.assertEqual(self.listed(), [])
        self.assertFalse(self.ledger.exists())
        added = self.cli("add", "--trusted", "--due", "2026-12-12", "--title", "x")
        self.assertTrue(self.ledger.read_text(encoding="utf-8").startswith("# Follow-ups\n\n<!-- FOLLOWUPS_JSONL -->\n\n```jsonl\n"))
        self.assertEqual(self.listed(), [added])

        empty = self.tmp / "empty"
        empty.mkdir()
        for args in (("list",), ("add", "--trusted", "--due", "2026-12-12", "--title", "x")):
            self.assertIn("bootstrap_workspace.py", self.cli(*args, workspace=empty, code=3))
        self.assertEqual(list(empty.iterdir()), [])
        self.assertIn("Refusing", self.cli("list", workspace=REPO_ROOT / "templates", code=3))

    def test_configured_workspace_is_used(self) -> None:
        self.cli("add", "--trusted", "--due", "2026-12-12", "--title", "external", flag=False,
                 env={"IRIS_WORKSPACE_DIR": str(self.workspace)})
        self.assertEqual([item["title"] for item in self.listed()], ["external"])

    def test_preflight_reads_the_ledger_that_the_cli_writes(self) -> None:
        # a/link -> b/sub: the file system and a lexical collapse disagree about "a/link/../workspace".
        (self.tmp / "a").mkdir()
        (self.tmp / "b" / "sub").mkdir(parents=True)
        shutil.copytree(self.workspace, self.tmp / "a" / "workspace")
        shutil.copytree(self.workspace, self.tmp / "b" / "workspace")
        self.symlink(self.tmp / "b" / "sub", self.tmp / "a" / "link")
        env = {"IRIS_WORKSPACE_DIR": os.path.join(str(self.tmp), "a", "link", "..", "workspace")}
        added = self.cli("add", "--trusted", "--due", "2000-01-01", "--title", "x", flag=False, env=env)
        proc = subprocess.run(
            [sys.executable, str(REPO_ROOT / "scripts" / "heartbeat_preflight.py")],
            capture_output=True, encoding="utf-8", env={**os.environ, **env}, check=True,
        )
        self.assertEqual(json.loads(proc.stdout)["due_followups"], [added])

    def symlink(self, target: Path, link: Path) -> None:
        try:
            os.symlink(target, link, target_is_directory=target.is_dir())
        except OSError as exc:
            if os.environ.get("CI"):
                raise
            self.skipTest(f"symbolic links are not available: {exc}")

    def assert_refused(self, message: str) -> None:
        for args in (("list",), ("add", "--trusted", "--due", "2026-12-12", "--title", "x")):
            self.assertIn(message, self.cli(*args, code=1))

    def test_refuses_linked_ledger(self) -> None:
        outside = self.tmp / "outside.md"
        outside.write_text(ledger(record()), encoding="utf-8")
        before = outside.read_bytes()
        self.ledger.unlink()
        self.symlink(outside, self.ledger)
        self.assert_refused("symbolic link")
        self.assertTrue(self.ledger.is_symlink())
        self.assertEqual(outside.read_bytes(), before)

    def test_refuses_linked_ops_directory(self) -> None:
        outside = self.tmp / "outside"
        shutil.copytree(self.workspace / "ops", outside)
        shutil.rmtree(self.workspace / "ops")
        self.symlink(outside, self.workspace / "ops")
        before = {path.name: path.read_bytes() for path in outside.iterdir()}
        self.assert_refused("symbolic link")
        self.assertEqual({path.name: path.read_bytes() for path in outside.iterdir()}, before)

    def test_never_writes_the_file_that_the_persona_link_reads(self) -> None:
        iris = self.workspace / "IRIS.md"
        before = self.ledger.read_bytes()
        iris.unlink()
        self.symlink(self.ledger, iris)
        self.assert_refused("human-owned and read-only")
        self.assertEqual(self.ledger.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
