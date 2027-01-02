"""共通スキル正本 `.agents/skills/` の一本化と、追跡 Markdown の相対リンクを検証する。"""

from __future__ import annotations

import os
import re
import subprocess
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
OLD_SKILL_PATH = re.compile(rb"\.pi[/\\]skills")
MARKDOWN_LINK = re.compile(r"\]\(([^)\s]+)\)")


def repository_files() -> list[str]:
    proc = subprocess.run(
        ["git", "ls-files", "-co", "--exclude-standard", "-z"], cwd=REPO_ROOT, check=True, capture_output=True
    )
    names = proc.stdout.decode("utf-8").split("\0")
    return [name for name in names if name and (REPO_ROOT / name).is_file()]


def anchors(path: Path) -> set[str]:
    """GitHub 形式の見出し anchor（重複見出しの連番は扱わない）。"""
    prose = re.sub(r"^ *```.*?^ *```", "", path.read_text(encoding="utf-8"), flags=re.MULTILINE | re.DOTALL)
    headings = re.findall(r"^#{1,6}\s+(.+?)\s*$", prose, re.MULTILINE)
    return {re.sub(r"[^\w\- ]", "", heading.lower()).replace(" ", "-") for heading in headings}


class SharedSkillsTests(unittest.TestCase):
    def test_no_file_or_reference_remains_at_the_old_location(self) -> None:
        own = Path(__file__).resolve().relative_to(REPO_ROOT).as_posix()
        stale = [
            name
            for name in repository_files()
            if name != own
            and (OLD_SKILL_PATH.search(name.encode()) or OLD_SKILL_PATH.search((REPO_ROOT / name).read_bytes()))
        ]
        self.assertEqual(stale, [])
        # ディレクトリ symlink や未追跡の置き直しはファイル一覧に現れない。
        self.assertFalse(os.path.lexists(REPO_ROOT / ".pi" / "skills"))

    def test_relative_markdown_links_resolve(self) -> None:
        checked, broken = 0, []
        for name in repository_files():
            if not name.endswith(".md"):
                continue
            for target in MARKDOWN_LINK.findall((REPO_ROOT / name).read_text(encoding="utf-8")):
                if ":" in target:  # URI は対象外
                    continue
                path, _, fragment = target.partition("#")
                linked = (REPO_ROOT / name).parent / path if path else REPO_ROOT / name
                checked += 1
                if not linked.exists() or (fragment and fragment not in anchors(linked)):
                    broken.append(f"{name} -> {target}")
        self.assertGreater(checked, 0)
        self.assertEqual(broken, [])


if __name__ == "__main__":
    unittest.main()
