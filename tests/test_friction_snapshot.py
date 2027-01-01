from __future__ import annotations

import io
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from itertools import product
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import friction_snapshot as friction
import heartbeat_preflight

REPO_ROOT = Path(__file__).resolve().parents[1]
REGISTER_SCRIPT = REPO_ROOT / "scripts" / "register_friction_task.ps1"
# 登録 ps1 を、タスク操作と py.exe をすべて関数で置き換えて実行する。本物が動かないように、
# (1) 構文木のコマンドが許可一覧の外なら実行しない (2) モジュールの自動読込を止める (3) スタブが関数であることを確かめる。
REGISTER_HARNESS = r"""
param([string]$Target, [string]$Mode)
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
Import-Module Microsoft.PowerShell.Management, Microsoft.PowerShell.Utility
$global:PSModuleAutoLoadingPreference = 'None'
$stubbed = 'Start-ScheduledTask', 'Get-ScheduledTask', 'Get-ScheduledTaskInfo', 'New-ScheduledTaskAction',
    'New-ScheduledTaskTrigger', 'New-ScheduledTaskSettingsSet', 'New-ScheduledTaskPrincipal', 'Register-ScheduledTask', 'py.exe'
$allowed = $stubbed + ('Split-Path', 'Join-Path', 'Resolve-Path', 'Test-Path', 'New-TimeSpan', 'Select-Object', 'Format-List')
$parseErrors = $null
$ast = [Management.Automation.Language.Parser]::ParseFile($Target, [ref]$null, [ref]$parseErrors)
$names = $ast.FindAll({ param($node) $node -is [Management.Automation.Language.CommandAst] }, $true) |
    ForEach-Object { [string]$_.GetCommandName() }
$unknown = @($names | Where-Object { $allowed -notcontains $_ })
if ($parseErrors.Count -or $unknown.Count) { throw "refused: parse=$($parseErrors.Count) unknown=$($unknown -join ',')" }

$global:calls = New-Object Collections.ArrayList
function Add-Call($Name, $Bound) {
    $call = @{ name = $Name }
    foreach ($key in $Bound.Keys) {
        $value = $Bound[$key]
        $call[$key] = if ($value -is [datetime]) { $value.ToString('HH:mm', [cultureinfo]::InvariantCulture) }
            elseif ($value -is [switch]) { $value.IsPresent } else { "$value" }
    }
    [void]$global:calls.Add($call)
}
function py.exe {
    $global:LASTEXITCODE = 0
    [void]$global:calls.Add(@{ name = 'py.exe'; argv = @($args | ForEach-Object { "$_" }) })
    $env:FAKE_PYTHON
}
function Start-ScheduledTask { [CmdletBinding()] param($TaskName) Add-Call 'Start-ScheduledTask' $PSBoundParameters }
function Get-ScheduledTask { [CmdletBinding()] param($TaskName)
    Add-Call 'Get-ScheduledTask' $PSBoundParameters
    [pscustomobject]@{ TaskName = $TaskName; State = 'Ready' } }
function Get-ScheduledTaskInfo { [CmdletBinding()] param($InputObject)
    Add-Call 'Get-ScheduledTaskInfo' @{}
    [pscustomobject]@{ LastTaskResult = 0 } }
function New-ScheduledTaskAction { [CmdletBinding()] param($Execute, $Argument, $WorkingDirectory)
    Add-Call 'New-ScheduledTaskAction' $PSBoundParameters; 'action' }
function New-ScheduledTaskTrigger { [CmdletBinding()] param([switch]$Daily, [datetime]$At)
    Add-Call 'New-ScheduledTaskTrigger' $PSBoundParameters; 'trigger' }
function New-ScheduledTaskSettingsSet { [CmdletBinding()] param([switch]$StartWhenAvailable, $MultipleInstances,
        [timespan]$ExecutionTimeLimit, [switch]$AllowStartIfOnBatteries, [switch]$DontStopIfGoingOnBatteries)
    Add-Call 'New-ScheduledTaskSettingsSet' $PSBoundParameters; 'settings' }
function New-ScheduledTaskPrincipal { [CmdletBinding()] param($UserId, $LogonType, $RunLevel)
    Add-Call 'New-ScheduledTaskPrincipal' $PSBoundParameters; 'principal' }
function Register-ScheduledTask { [CmdletBinding()] param($TaskName, $Description, $Action, $Trigger, $Settings,
        $Principal, [switch]$Force)
    Add-Call 'Register-ScheduledTask' $PSBoundParameters
    # 同名タスクがあるときの本物と同じく、終了させないエラーを出す。
    if ($env:FAKE_TASK_EXISTS) { Write-Error 'task already exists' } }
foreach ($name in $stubbed) {
    if ((Get-Command $name).CommandType -ne 'Function') { throw "stub missing: $name" }
}

$failed = $false
try {
    if ($Mode -eq 'Install') { & $Target -Mode Install -Distro 'Ubuntu' -At '09:15' | Out-Null }
    else { & $Target -Mode $Mode | Out-Null }
} catch { $failed = $true; $message = "$_" }
ConvertTo-Json -Depth 4 @{ failed = $failed; error = $message; calls = @($global:calls) }
"""

NOW = datetime(2030, 1, 1, 9, tzinfo=timezone(timedelta(hours=9)))
FIELDS = ("tool_calls", "tool_errors", "approved", "timed_out", "review_events", "parent_sessions", "child_sessions")


def payload(host, since, finished, status, counts=None):
    result = dict(version=1, host=host, since=since, finished_at=int(finished.timestamp()), status=status)
    if counts is not None:
        result["counts"] = counts
    return result


def run_main(args):
    # Linux の CI でも Windows 専用の入口を通す（差し替えはこのモジュール内だけ）。
    with patch.object(friction, "sys", SimpleNamespace(platform="win32")), \
            patch.object(sys, "argv", ["friction_snapshot.py", *args]), \
            redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
        code = friction.main()
    return code, out.getvalue(), err.getvalue()


def run_windows(directory, windows, wsl):
    # 収集はスタブで、WSL も実ログも使わない。
    with patch.object(friction, "collect", return_value=windows) as collect, \
            patch.object(friction, "collect_wsl", return_value=wsl) as collect_wsl:
        result = run_main(["run-windows", "--workspace", directory, "--wsl-distro", "distro"])
    return (*result, collect, collect_wsl)


class SnapshotTests(unittest.TestCase):
    def test_projection_accepts_sparse_zeros_and_rejects_missing_or_inconsistent_metrics(self):
        # 集計元は件数 0 のキーを省く。省略が正当な形と、欠落・不整合の形を分ける。
        def run(report):
            return friction.project(report, {"rules": {}}, {"session_counts": {"parent": 0, "child": 0}})

        valid = (
            ({}, {}, (0, 0)),
            ({"tool_calls": 0, "tool_errors": 0}, {}, (0, 0)),
            ({"assistant_turns": 2, "tool_calls": 0}, {}, (0, 0)),
            ({"assistant_turns": 1, "tool_calls": 3, "tool_errors": 2}, {"bash": 1, "read": 1}, (3, 2)),
            # 前日開始のツールが対象期間に入ってから失敗する場合。
            ({"tool_errors": 1}, {"bash": 1}, (0, 1)),
        )
        for metrics, errors, expected in valid:
            counts = run({"metrics": metrics, "errors_by_tool": errors})
            self.assertEqual((counts["tool_calls"], counts["tool_errors"]), expected, (metrics, errors))
        invalid = [{"metrics": {}}, {"errors_by_tool": {}}, {"metrics": {}, "errors_by_tool": []},
                   {"metrics": [], "errors_by_tool": {}}]
        invalid += [{"metrics": metrics, "errors_by_tool": errors} for metrics, errors in (
            ({"assistant_turns": 1}, {}),
            ({"assistant_turns": "1", "tool_calls": 1}, {}),
            ({}, {"bash": 1}),
            ({"tool_errors": 1}, {}),
            ({"tool_errors": 2}, {"bash": 1}),
            ({"tool_errors": 1}, {"bash": True}),
            ({}, {"bash": 1, "read": -1}),
        )]
        for report in invalid:
            with self.subTest(report=report), self.assertRaises((ValueError, KeyError, TypeError, AttributeError)):
                run(report)

    def test_bounded_freshness_and_shape_contract(self):
        # 期間、日付境界、型、状態、順序を独立した期待表と全組合せで照合する。
        periods = {"2029-12-29": "stale", "2029-12-31": "ok", "2030-01-01": "invalid"}
        finishes = {NOW.replace(day=1, hour=0): "ok", NOW: "ok", NOW + timedelta(seconds=1): "invalid",
                    NOW.replace(hour=0) - timedelta(seconds=1): "stale"}
        seen = set()
        explored = 0
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "snapshot.json"
            variants = ("valid", "extra", "wrong_host", "string_counts", "bool_counts", "negative", "extra_count")
            for since, finished, state, variant in product(periods, finishes, ("ok", "scan_failed"), variants):
                counts = dict.fromkeys(FIELDS, 0)
                raw = payload("windows", since, finished, state, counts if state == "ok" else None)
                if variant == "extra":
                    raw["private_excerpt"] = "must not pass"
                if variant == "wrong_host":
                    raw["host"] = "wsl"
                if variant not in ("valid", "extra", "wrong_host"):
                    raw["counts"] = {**counts, **{
                        "string_counts": {"tool_calls": "0"}, "bool_counts": {"tool_calls": False},
                        "negative": {"tool_calls": -1}, "extra_count": {"must not pass": 1},
                    }[variant]}
                path.write_text(json.dumps(raw), encoding="utf-8")
                candidates = (periods[since], finishes[finished])
                expected = ("invalid" if variant != "valid" or "invalid" in candidates else
                            "stale" if "stale" in candidates else state)
                expected_record = {"status": expected}
                if expected not in ("invalid", "stale"):
                    expected_record = {key: value for key, value in raw.items() if key not in ("version", "host")}
                self.assertEqual(friction.read_snapshot(path, "windows", NOW), expected_record,
                                 (since, finished, state, variant))
                explored += 1
                seen.add(expected)
        self.assertEqual(explored, 168)
        self.assertEqual(seen, {"ok", "scan_failed", "stale", "invalid"})

    def test_preflight_opt_in_isolates_hosts_and_discloses_only_counts(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            snapshots = workspace / "ops" / "friction-snapshots"
            snapshots.mkdir(parents=True)
            counts = dict.fromkeys(FIELDS, 0)
            valid = payload("wsl", "2029-12-31", NOW, "ok", counts)
            friction.publish(snapshots, "wsl", valid)
            self.assertNotIn("friction", heartbeat_preflight.preflight(workspace, NOW))
            (snapshots / "enabled").touch()
            result = heartbeat_preflight.preflight(workspace, NOW)["friction"]
            self.assertEqual(result["windows"], {"status": "missing"})
            self.assertEqual(result["wsl"]["counts"], counts)
            # 壊れた JSON、内容は正しいが上限超過、任意文字列の status は、どれも中身を出さず invalid。
            windows = payload("windows", "2029-12-31", NOW, "ok", counts)
            for text in ("{", json.dumps(windows) + " " * 4096,
                         json.dumps(payload("windows", "2029-12-31", NOW, "must not pass"))):
                (snapshots / "windows.json").write_text(text, encoding="ascii")
                self.assertEqual(heartbeat_preflight.preflight(workspace, NOW)["friction"]["windows"],
                                 {"status": "invalid"}, text[:80])
            with patch.object(Path, "replace", side_effect=PermissionError):
                with self.assertRaises(PermissionError):
                    friction.publish(snapshots, "wsl", payload("wsl", "2029-12-31", NOW, "scan_failed"))
            self.assertEqual(sorted(x.name for x in snapshots.iterdir()), ["enabled", "windows.json", "wsl.json"])
            self.assertEqual(json.loads((snapshots / "wsl.json").read_text()), valid)

    def test_collector_filters_scanner_output_and_cleans_temporary_reports(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            agent = home / ".pi" / "agent"
            (agent / "sessions").mkdir(parents=True)
            review = agent / "extensions" / "pi-permission-system" / "logs" / "pi-permission-system-permission-review.jsonl"
            review.parent.mkdir(parents=True)
            review.touch()
            scanner = home / "scanner.py"
            scanner.write_text(
                "import json, sys\nfrom pathlib import Path\n"
                "with Path(__file__).with_name('argv.jsonl').open('a') as log:\n"
                "    log.write(json.dumps(sys.argv[1:]) + '\\n')\n"
                "if '--approvals' in sys.argv:\n"
                "    print(json.dumps({'rules': {'private/path': {'counts': {'\\u627f\\u8a8d': 2, '\\u6642\\u9593\\u5207\\u308c': 1}, 'total': 4}}}))\n"
                "elif '--models' in sys.argv:\n"
                "    print(json.dumps({'session_counts': {'parent': 5, 'child': 6}, 'examples': ['private']}))\n"
                "else:\n"
                "    target = Path(sys.argv[sys.argv.index('--out') + 1]) / 'report-day'\n"
                "    target.mkdir()\n"
                "    errors = {} if Path(__file__).with_name('partial').exists() else {'private-tool': 3}\n"
                "    report = {'metrics': {'tool_calls': 7, 'tool_errors': 3}, 'errors_by_tool': errors, 'excerpts': ['private']}\n"
                "    (target / 'report.json').write_text(json.dumps(report))\n"
                "if Path(__file__).with_name('fail').exists():\n    sys.exit(1)\n",
                encoding="utf-8",
            )
            with patch.object(Path, "home", return_value=home), patch.object(tempfile, "tempdir", directory):
                result = friction.collect("windows", "2029-12-31", scanner)
                self.assertEqual(result["counts"], dict(zip(FIELDS, (7, 3, 2, 1, 4, 5, 6))))
                self.assertNotIn("private", json.dumps(result))
                self.assertEqual(list(home.glob("iris-friction-*")), [])
                # 3 回の呼び出しは同じ対象と期間で、分岐ごとの引数だけが違う。
                calls = [json.loads(line) for line in (home / "argv.jsonl").read_text().splitlines()]
                out = calls[0][-1]
                base = ["--root", str(agent / "sessions"), "--since", "2029-12-31"]
                self.assertEqual(calls, [base + ["--out", out],
                                         base + ["--approvals", "--json", "--review-log", str(review)],
                                         base + ["--models", "--json"]])
                self.assertEqual((Path(out).parent, Path(out).name[:14]), (home, "iris-friction-"))
                # 内訳の欠けた報告は、件数があっても正常にしない。
                (home / "partial").touch()
                self.assertEqual(friction.collect("windows", "2029-12-31", scanner)["status"], "invalid_output")
                (home / "partial").unlink()
                # 出力が揃っていても非 0 終了は失敗。時間切れは別の状態にする。
                (home / "fail").touch()
                failed = friction.collect("windows", "2029-12-31", scanner)
                self.assertEqual((failed["status"], "counts" in failed), ("scan_failed", False))
                with patch.object(friction.subprocess, "run", side_effect=subprocess.TimeoutExpired("scan", 1)):
                    self.assertEqual(friction.collect("windows", "2029-12-31", scanner)["status"], "scan_timeout")
                review.unlink()
                self.assertEqual(friction.collect("windows", "2029-12-31", scanner)["status"], "source_unavailable")

    def test_wsl_reply_is_revalidated_and_launch_failure_is_distinct(self):
        # wsl.exe は起動せず、2 回の呼び出し（パス変換、集計）の応答だけを差し替える。
        valid = payload("wsl", "2029-12-31", NOW, "ok", dict.fromkeys(FIELDS, 0))
        replies = (
            (json.dumps(valid).encode(), "ok"),
            (json.dumps({**valid, "host": "windows"}).encode(), "invalid_output"),
            (json.dumps({**valid, "since": "2029-12-30"}).encode(), "invalid_output"),
            (json.dumps(valid).encode() + b" " * 4096, "invalid_output"),
            (subprocess.CalledProcessError(1, "wsl"), "wsl_unavailable"),
        )
        prefix = ("wsl.exe", "--distribution", "distro", "--exec")
        commands = [(*prefix, "wslpath", "-a", str(friction.SCRIPT)),
                    (*prefix, "/usr/bin/python3", "/mnt/x/script.py", "collect", "wsl", "2029-12-31")]
        for reply, expected in replies:
            with patch.object(friction.subprocess, "check_output", side_effect=[b"/mnt/x/script.py\n", reply]) as stub:
                self.assertEqual(friction.collect_wsl("distro", "2029-12-31")["status"], expected, reply)
            self.assertEqual([call.args[0] for call in stub.call_args_list], commands)
        with patch.object(friction.subprocess, "check_output", side_effect=[b"not-absolute\n"]):
            self.assertEqual(friction.collect_wsl("distro", "2029-12-31")["status"], "wsl_unavailable")

    def test_enable_requires_both_hosts_to_be_current_and_ok(self):
        since = friction.since_for(datetime.now().astimezone())
        with tempfile.TemporaryDirectory() as directory:
            snapshots = Path(directory) / "ops" / "friction-snapshots"
            snapshots.mkdir(parents=True)

            def enable():
                return run_main(["enable", "--workspace", directory])[0]

            counts = dict.fromkeys(FIELDS, 0)
            friction.publish(snapshots, "windows", friction.snapshot("windows", since, "ok", counts))
            friction.publish(snapshots, "wsl", friction.snapshot("wsl", since, "scan_failed"))
            self.assertEqual((enable(), (snapshots / "enabled").exists()), (1, False))
            friction.publish(snapshots, "wsl", friction.snapshot("wsl", since, "ok", counts))
            self.assertEqual((enable(), (snapshots / "enabled").exists()), (0, True))
            with patch.object(Path, "touch", side_effect=AssertionError("existing marker was modified")):
                self.assertEqual(enable(), 0)

    def test_registered_task_command_publishes_both_hosts_and_reports_partial_failure(self):
        # 登録済みタスクの引数名と終了コードを固定する。収集はスタブで、WSL も実ログも使わない。
        since = friction.since_for(datetime.now().astimezone())
        windows = friction.snapshot("windows", since, "ok", dict.fromkeys(FIELDS, 0))
        wsl = friction.snapshot("wsl", since, "wsl_unavailable")
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "ops").mkdir()
            code, out, err, collect, collect_wsl = run_windows(directory, windows, wsl)
            self.assertEqual((code, json.loads(out), err), (1, {"windows": "ok", "wsl": "wsl_unavailable"}, ""))
            self.assertEqual(collect.call_args.args[:2], ("windows", since))
            collect_wsl.assert_called_once_with("distro", since)
            snapshots = Path(directory) / "ops" / "friction-snapshots"
            self.assertEqual({path.name: json.loads(path.read_text()) for path in snapshots.iterdir()},
                             {"windows.json": windows, "wsl.json": wsl})

    def test_publish_failure_is_isolated_per_host_and_keeps_the_previous_result(self):
        since = friction.since_for(datetime.now().astimezone())
        old = {host: friction.snapshot(host, since, "scan_timeout") for host in friction.HOSTS}
        new = {host: friction.snapshot(host, since, "ok", dict.fromkeys(FIELDS, 0)) for host in friction.HOSTS}
        real_replace = Path.replace
        for failing, other in (friction.HOSTS, friction.HOSTS[::-1]):
            def replace(source, target):
                if Path(target).name == f"{failing}.json":
                    raise PermissionError(13, "denied", str(target))
                return real_replace(source, target)

            with self.subTest(failing), tempfile.TemporaryDirectory() as directory:
                snapshots = Path(directory) / "ops" / "friction-snapshots"
                snapshots.mkdir(parents=True)
                for host in friction.HOSTS:
                    friction.publish(snapshots, host, old[host])
                with patch.object(Path, "replace", replace):
                    code, out, err, _, _ = run_windows(directory, new["windows"], new["wsl"])
                self.assertEqual((code, json.loads(out), err), (1, {failing: "publish_failed", other: "ok"}, ""))
                self.assertEqual({path.name: json.loads(path.read_text()) for path in snapshots.iterdir()},
                                 {f"{failing}.json": old[failing], f"{other}.json": new[other]})

    def test_unusable_workspace_is_a_short_fixed_failure(self):
        since = friction.since_for(datetime.now().astimezone())
        new = [friction.snapshot(host, since, "ok", dict.fromkeys(FIELDS, 0)) for host in friction.HOSTS]
        failure = {"error": "workspace_unavailable"}
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "ops").mkdir()
            snapshots = Path(directory) / "ops" / "friction-snapshots"
            snapshots.touch()
            code, out, err, collect, _ = run_windows(directory, *new)
            self.assertEqual((code, json.loads(out), err), (1, failure, ""))
            collect.assert_not_called()
            snapshots.unlink()
            snapshots.mkdir()
            for host, result in zip(friction.HOSTS, new):
                friction.publish(snapshots, host, result)
            with patch.object(Path, "touch", side_effect=PermissionError(13, "denied", directory)):
                code, out, err = run_main(["enable", "--workspace", directory])
            self.assertEqual((code, json.loads(out.splitlines()[-1]), err), (1, failure, ""))
            self.assertNotIn(directory, out)

    def test_unverifiable_opt_in_marker_neither_enables_nor_falls_back(self):
        real_lstat = Path.lstat
        clock = datetime.now().astimezone()
        counts = dict.fromkeys(FIELDS, 0)
        closed = {host: {"status": "invalid"} for host in friction.HOSTS}
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            marker = workspace / "ops" / "friction-snapshots" / "enabled"
            marker.mkdir(parents=True)
            for host in friction.HOSTS:
                friction.publish(marker.parent, host, payload(host, friction.since_for(clock), clock, "ok", counts))

            def check_invalid():
                report = heartbeat_preflight.preflight(workspace, clock)
                self.assertEqual((report["friction"], report["due_followups"]), (closed, []))
                with patch.object(friction, "datetime", wraps=datetime) as time, \
                        patch.object(Path, "touch", side_effect=AssertionError("invalid marker was modified")):
                    time.now.return_value = clock
                    code, out, err = run_main(["enable", "--workspace", directory])
                self.assertEqual((code, json.loads(out), err), (1, {"error": "invalid_marker"}, ""))

            check_invalid()
            marker.rmdir()
            for invalid in (PermissionError(13, "denied"), SimpleNamespace(st_mode=stat.S_IFLNK)):
                def lstat(path, *args, **kwargs):
                    if path != marker:
                        return real_lstat(path, *args, **kwargs)
                    if isinstance(invalid, OSError):
                        raise invalid
                    return invalid

                # リンク切れは Windows のリンク作成権限に頼らず、lstat の結果だけを代用する。
                with self.subTest(invalid=invalid), patch.object(Path, "lstat", lstat):
                    check_invalid()
            self.assertNotIn("friction", heartbeat_preflight.preflight(workspace, clock))


@unittest.skipUnless(os.name == "nt", "登録 ps1 は Windows 専用。Windows PowerShell のある環境でだけ検査する")
class RegistrationScriptTests(unittest.TestCase):
    def run_register(self, directory, mode, exists=False):
        harness = Path(directory) / "harness.ps1"
        harness.write_text(REGISTER_HARNESS, encoding="utf-8-sig")
        (Path(directory) / "ops").mkdir(exist_ok=True)
        # 親が PowerShell 7 のときの PSModulePath を引き継ぐと、Windows PowerShell が標準モジュールを読めない。
        env = {key: value for key, value in os.environ.items() if key.upper() != "PSMODULEPATH"}
        env.update(IRIS_WORKSPACE_DIR=directory, FAKE_PYTHON=sys.executable, FAKE_TASK_EXISTS="1" if exists else "")
        process = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-File", str(harness),
             "-Target", str(REGISTER_SCRIPT), "-Mode", mode],
            capture_output=True, encoding="utf-8", errors="replace", env=env, timeout=60, check=False,
        )
        self.assertEqual(process.returncode, 0, process.stderr)
        return json.loads(process.stdout)

    def test_install_creates_only_a_new_task_with_the_documented_arguments(self):
        with tempfile.TemporaryDirectory() as directory:
            result = self.run_register(directory, "Install")
            self.assertFalse(result["failed"], result["error"])
            self.assertEqual([call["name"] for call in result["calls"]], [
                "py.exe", "New-ScheduledTaskAction", "New-ScheduledTaskTrigger", "New-ScheduledTaskSettingsSet",
                "New-ScheduledTaskPrincipal", "Register-ScheduledTask"])
            launcher, action, trigger, settings, principal, register = result["calls"]
            self.assertEqual(launcher["argv"], ["-3", "-c", "import sys; print(sys.executable)"])
            script = REPO_ROOT / "scripts" / "friction_snapshot.py"
            # CI の一時フォルダーは短い形（8.3）で渡り得るので、workspace は実体で比べる。
            argument = re.fullmatch(
                f'"{re.escape(str(script))}" run-windows --workspace "([^"]+)" --wsl-distro "Ubuntu"',
                action.pop("Argument"))
            self.assertIsNotNone(argument)
            self.assertEqual(os.path.realpath(argument[1]), os.path.realpath(directory))
            self.assertEqual(action, {
                "name": "New-ScheduledTaskAction", "Execute": sys.executable, "WorkingDirectory": str(REPO_ROOT)})
            self.assertEqual((trigger["Daily"], trigger["At"]), (True, "09:15"))
            self.assertEqual(settings, {
                "name": "New-ScheduledTaskSettingsSet", "StartWhenAvailable": True, "MultipleInstances": "IgnoreNew",
                "ExecutionTimeLimit": "00:20:00", "AllowStartIfOnBatteries": True,
                "DontStopIfGoingOnBatteries": True})
            self.assertEqual((principal["LogonType"], principal["RunLevel"]), ("Interactive", "Limited"))
            self.assertEqual(register["TaskName"], "Iris-Friction-Collect")
            self.assertEqual(register["ErrorAction"], "Stop")
            self.assertNotIn("Force", register)

    def test_existing_task_fails_the_install_and_status_only_reads(self):
        with tempfile.TemporaryDirectory() as directory:
            result = self.run_register(directory, "Install", exists=True)
            self.assertTrue(result["failed"])
            self.assertEqual(result["calls"][-1]["name"], "Register-ScheduledTask")
            result = self.run_register(directory, "Status")
            self.assertFalse(result["failed"], result["error"])
            self.assertEqual([call["name"] for call in result["calls"]], ["Get-ScheduledTask", "Get-ScheduledTaskInfo"])


if __name__ == "__main__":
    unittest.main()
