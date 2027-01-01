#!/usr/bin/env python3
"""Guard script ensuring repository files do not leak site-specific IDs, paths, hosts, or tokens."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

DUMMY_UUID = "00000000-0000-0000-0000-000000000000"

SUSPICIOUS_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("T3 thread URI", re.compile(r"t3-thread://v\d+/[0-9a-f-]+", re.IGNORECASE)),
    (
        "Private IPv4 / Tailscale CGNAT",
        re.compile(
            r"\b(?:10\.\d{1,3}|192\.168|172\.(?:1[6-9]|2\d|3[01])|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7]))\.\d{1,3}\.\d{1,3}\b"
        ),
    ),
    ("Tailscale / local domain", re.compile(r"\b[a-z0-9-]+\.(?:ts\.net|internal|corp|lan)\b", re.IGNORECASE)),
    ("Windows user home path", re.compile(r"[A-Za-z]:[/\\]Users[/\\][A-Za-z0-9._-]+", re.IGNORECASE)),
    ("WSL mounted user path", re.compile(r"/mnt/[a-z]/Users/[A-Za-z0-9._-]+", re.IGNORECASE)),
    ("Linux/macOS user home path", re.compile(r"(?:/home/|/Users/)[A-Za-z0-9._-]+")),
    ("Email address", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")),
    ("Private key header", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("Credential token prefix", re.compile(r"\b(?:ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|AKIA[0-9A-Z]{16})\b")),
    (
        "Non-dummy UUID",
        re.compile(
            r"\b(?!00000000-0000-0000-0000-000000000000\b)[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
            re.IGNORECASE,
        ),
    ),
)


FORBIDDEN_PATH_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("Site-local workspace path", re.compile(r"^workspace(?:/|$)")),
    ("Temporary directory path", re.compile(r"^\.tmp(?:/|$)")),
    ("Local MCP config", re.compile(r"^\.pi/mcp\.json$")),
    ("Local override file", re.compile(r"(?:^|/).+\.local\.(?:json|md)$")),
)


def list_candidate_files(repo_root: Path) -> list[Path]:
    proc = subprocess.run(
        ["git", "ls-files", "-co", "--exclude-standard", "-z"],
        cwd=repo_root,
        check=True,
        capture_output=True,
    )
    raw = proc.stdout.decode("utf-8", errors="surrogateescape")
    return [repo_root / p for p in raw.split("\0") if p]


def scan_files(repo_root: Path, files: list[Path]) -> list[str]:
    findings: list[str] = []
    self_rel = Path("scripts/check_no_site_data.py")
    test_file_rel = Path("tests/test_iris_tools.py")

    for file_path in files:
        rel = file_path.relative_to(repo_root)
        rel_posix = rel.as_posix()
        for label, pattern in FORBIDDEN_PATH_RULES:
            if pattern.search(rel_posix):
                findings.append(f"{rel_posix}:1: [Forbidden path: {label}] must never be tracked in Git")
        if rel in (self_rel, test_file_rel):
            continue
        if file_path.is_symlink():
            # Git stores only the target string; following it could print local, untracked data.
            raw_bytes = os.fsencode(os.readlink(file_path))
        elif file_path.is_file():
            raw_bytes = file_path.read_bytes()
        else:
            continue
        try:
            text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            findings.append(f"{rel}:1: [Non-UTF8 file] binary or non-UTF8 content in repository")
            continue
        for lineno, line in enumerate(text.splitlines(), start=1):
            for label, pattern in SUSPICIOUS_PATTERNS:
                if pattern.search(line):
                    findings.append(f"{rel}:{lineno}: [{label}] {line.strip()[:120]}")
    return findings


def main() -> int:
    repo_root = Path(__file__).resolve().parent.parent
    files = list_candidate_files(repo_root)
    findings = scan_files(repo_root, files)
    if findings:
        print("Site-specific or sensitive data detected in repository files:", file=sys.stderr)
        for item in findings:
            print(f"  - {item}", file=sys.stderr)
        return 1
    print(f"OK: {len(files)} repository files clean (no site-specific data).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
