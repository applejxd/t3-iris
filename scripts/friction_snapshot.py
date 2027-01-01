#!/usr/bin/env python3
"""摩擦集計の数値だけを定時ジョブから朝刊へ渡す。"""

from __future__ import annotations

import argparse
import json
import os
import stat
import subprocess
import sys
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path

HOSTS = ("windows", "wsl")
FIELDS = ("tool_calls", "tool_errors", "approved", "timed_out", "review_events", "parent_sessions", "child_sessions")
FAILURES = {"source_unavailable", "scan_failed", "scan_timeout", "invalid_output", "wsl_unavailable"}
LIMIT = 4096
SCAN_TIMEOUT = 150
SCRIPT = Path(__file__).resolve()


def count(value: object) -> int:
    if type(value) is not int or not 0 <= value < 2**53:
        raise ValueError("invalid count")
    return value


def day(value: str) -> date:
    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value:
        raise ValueError("expected YYYY-MM-DD")
    return parsed


def since_for(moment: datetime) -> str:
    return (moment.date() - timedelta(days=1)).isoformat()


def project(report: dict, approvals: dict, models: dict) -> dict:
    metrics = report["metrics"]
    errors_by_tool = report["errors_by_tool"]
    sessions = models["session_counts"]
    if not isinstance(metrics, dict) or not isinstance(errors_by_tool, dict):
        raise ValueError("invalid metrics")
    # 集計元は件数 0 のキーを省く。省略を 0 と読むのは、同じ報告の他の値と矛盾しない場合だけ。
    # 呼出しと結果はそれぞれの時刻で絞るため、期間をまたぐと tool_errors > tool_calls もあり得る。
    if count(metrics.get("assistant_turns", 0)) and "tool_calls" not in metrics:
        raise ValueError("missing tool_calls")
    tool_errors = count(metrics.get("tool_errors", 0))
    if tool_errors != sum(count(value) for value in errors_by_tool.values()):
        raise ValueError("inconsistent tool_errors")
    approved = timed_out = events = 0
    for rule in approvals["rules"].values():
        counts = rule["counts"]
        approved += count(counts.get("承認", 0))
        timed_out += count(counts.get("時間切れ", 0))
        events += count(rule["total"])
    return {
        "tool_calls": count(metrics.get("tool_calls", 0)),
        "tool_errors": tool_errors,
        "approved": count(approved),
        "timed_out": count(timed_out),
        "review_events": count(events),
        "parent_sessions": count(sessions["parent"]),
        "child_sessions": count(sessions["child"]),
    }


def validate(raw: object, *, host: str, since: str) -> dict:
    if not isinstance(raw, dict) or type(raw.get("version")) is not int or raw["version"] != 1:
        raise ValueError("invalid version")
    if raw.get("host") != host or raw.get("since") != since:
        raise ValueError("invalid source or period")
    count(raw["finished_at"])
    fields = {"version", "host", "since", "finished_at", "status"}
    status = raw.get("status")
    if status == "ok":
        counts = raw["counts"]
        if set(raw) != fields | {"counts"} or not isinstance(counts, dict) or set(counts) != set(FIELDS):
            raise ValueError("invalid public fields")
        for value in counts.values():
            count(value)
    elif not isinstance(status, str) or status not in FAILURES or set(raw) != fields:
        raise ValueError("invalid failure")
    return raw


def snapshot(host: str, since: str, status: str, counts: dict | None = None) -> dict:
    result = {"version": 1, "host": host, "since": since, "finished_at": int(datetime.now().timestamp()), "status": status}
    if counts is not None:
        result["counts"] = counts
    return validate(result, host=host, since=since)


def collect(host: str, since: str, scanner: Path) -> dict:
    agent = Path.home() / ".pi" / "agent"
    sessions = agent / "sessions"
    review = agent / "extensions" / "pi-permission-system" / "logs" / "pi-permission-system-permission-review.jsonl"
    try:
        if not scanner.is_file() or not sessions.is_dir() or not review.is_file():
            return snapshot(host, since, "source_unavailable")
        if not all(os.access(p, os.R_OK) for p in (scanner, sessions, review)):
            return snapshot(host, since, "source_unavailable")
        # 抜粋を含み得るスキャナー出力は、この環境の一時領域だけに置く。
        with tempfile.TemporaryDirectory(prefix="iris-friction-") as tmp:
            base = (sys.executable, str(scanner), "--root", str(sessions), "--since", since)

            def scan(*args: str) -> bytes:
                process = subprocess.run((*base, *args), cwd=tmp, stdout=subprocess.PIPE,
                                         stderr=subprocess.DEVNULL, timeout=SCAN_TIMEOUT, check=True)
                return process.stdout

            scan("--out", tmp)
            report_path, = Path(tmp).glob("*/report.json")
            report = json.loads(report_path.read_text(encoding="utf-8"))
            approvals = json.loads(scan("--approvals", "--json", "--review-log", str(review)))
            models = json.loads(scan("--models", "--json"))
            return snapshot(host, since, "ok", project(report, approvals, models))
    except subprocess.TimeoutExpired:
        return snapshot(host, since, "scan_timeout")
    except (subprocess.CalledProcessError, OSError):
        return snapshot(host, since, "scan_failed")
    except (ValueError, KeyError, TypeError, AttributeError):
        return snapshot(host, since, "invalid_output")


def collect_wsl(distro: str, since: str) -> dict:
    wsl = ("wsl.exe", "--distribution", distro)
    try:
        path = subprocess.check_output((*wsl, "--exec", "wslpath", "-a", str(SCRIPT)),
                                       stderr=subprocess.DEVNULL, timeout=20).decode("utf-8").strip()
        if not path.startswith("/") or "\n" in path:
            return snapshot("wsl", since, "wsl_unavailable")
        raw = subprocess.check_output((*wsl, "--exec", "/usr/bin/python3", path, "collect", "wsl", since),
                                      stderr=subprocess.DEVNULL, timeout=3 * SCAN_TIMEOUT + 30)
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return snapshot("wsl", since, "wsl_unavailable")
    try:
        if len(raw) > LIMIT:
            raise ValueError("oversize")
        return validate(json.loads(raw), host="wsl", since=since)
    except (ValueError, KeyError, TypeError, RecursionError):
        return snapshot("wsl", since, "invalid_output")


def publish(directory: Path, host: str, result: dict) -> None:
    validate(result, host=host, since=result["since"])
    temp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, delete=False) as stream:
            temp = Path(stream.name)
            json.dump(result, stream, ensure_ascii=True)
            stream.write("\n")
        temp.replace(directory / f"{host}.json")
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def read_snapshot(path: Path, host: str, now: datetime) -> dict:
    try:
        with path.open("rb") as stream:
            text = stream.read(LIMIT + 1)
        if len(text) > LIMIT:
            raise ValueError("oversize")
        raw = json.loads(text)
        since = raw["since"]
        day(since)
        result = validate(raw, host=host, since=since)
        finished = datetime.fromtimestamp(result["finished_at"], tz=now.tzinfo)
        if finished.timestamp() > now.timestamp() or since > since_for(now):
            return {"status": "invalid"}
        if since != since_for(now) or finished.date() != now.date():
            return {"status": "stale"}
        return {key: value for key, value in result.items() if key not in ("version", "host")}
    except FileNotFoundError:
        return {"status": "missing"}
    except (ValueError, KeyError, TypeError, OverflowError, OSError, RecursionError):
        return {"status": "invalid"}


def marker_status(marker: Path) -> str | None:
    # リンク切れも「印なし」と扱わない。読取と有効化で同じ判定を使う。
    try:
        mode = marker.lstat().st_mode
    except FileNotFoundError:
        return None
    except OSError:
        return "invalid"
    return "enabled" if stat.S_ISREG(mode) else "invalid"


def read_workspace(workspace: Path, now: datetime) -> dict | None:
    directory = workspace / "ops" / "friction-snapshots"
    status = marker_status(directory / "enabled")
    if status is None:
        return None
    if status != "enabled":
        # 印を確認できない場合は、従来の集計へ戻さず固定の失敗にする。
        return {host: {"status": "invalid"} for host in HOSTS}
    return {host: read_snapshot(directory / f"{host}.json", host, now) for host in HOSTS}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    local = modes.add_parser("collect")
    local.add_argument("host", choices=HOSTS)
    local.add_argument("since", type=day)
    daily = modes.add_parser("run-windows")
    daily.add_argument("--workspace", type=Path, required=True)
    daily.add_argument("--wsl-distro", required=True)
    enable = modes.add_parser("enable")
    enable.add_argument("--workspace", type=Path, required=True)
    args = parser.parse_args()
    scanner = Path.home() / ".agents" / "skills" / "session-ops" / "scripts" / "friction_scan.py"
    if args.mode == "collect":
        print(json.dumps(collect(args.host, args.since.isoformat(), scanner)))
        return 0
    try:
        if sys.platform != "win32" or not (args.workspace / "ops").is_dir():
            parser.error("requires the Windows runtime and an initialized workspace")
        directory = args.workspace / "ops" / "friction-snapshots"
        now = datetime.now().astimezone()
        if args.mode == "enable":
            states = {host: read_snapshot(directory / f"{host}.json", host, now)["status"] for host in HOSTS}
            if not all(state == "ok" for state in states.values()):
                print(json.dumps(states))
                return 1
            marker = directory / "enabled"
            status = marker_status(marker)
            if status is None:
                # 照会後に別のファイルが現れた場合は、触らず失敗する。
                marker.touch(exist_ok=False)
                status = marker_status(marker)
            if status != "enabled":
                print(json.dumps({"error": "invalid_marker"}))
                return 1
            print(json.dumps(states))
            return 0
        directory.mkdir(exist_ok=True)
    except OSError:
        # 絶対パスや traceback を出さない。
        print(json.dumps({"error": "workspace_unavailable"}))
        return 1
    since = since_for(now)
    gather = {"windows": lambda: collect("windows", since, scanner),
              "wsl": lambda: collect_wsl(args.wsl_distro, since)}
    states = {}
    for host, run in gather.items():
        result = run()
        try:
            publish(directory, host, result)
            states[host] = result["status"]
        except OSError:
            # 以前の結果は残す。もう片方の環境は続ける。
            states[host] = "publish_failed"
    print(json.dumps(states))
    return int(any(state != "ok" for state in states.values()))


if __name__ == "__main__":
    raise SystemExit(main())
