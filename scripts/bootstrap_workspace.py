#!/usr/bin/env python3
"""Idempotently initialize gitignored site-local workspace/ from templates/."""

from __future__ import annotations

import json
import shutil
from pathlib import Path


def bootstrap(repo_root: Path) -> list[str]:
    templates_dir = repo_root / "templates"
    workspace_dir = repo_root / "workspace"
    created: list[str] = []

    for sub in ("registry", "ops", "ops/decisions-inbox", "notes", "staging", "memory", "routines"):
        target_sub = workspace_dir / sub
        if not target_sub.exists():
            target_sub.mkdir(parents=True, exist_ok=True)
            created.append(str(target_sub.relative_to(repo_root)))

    if templates_dir.is_dir():
        for src_file in sorted(templates_dir.rglob("*.md")):
            rel = src_file.relative_to(templates_dir)
            dest_file = workspace_dir / rel
            dest_file.parent.mkdir(parents=True, exist_ok=True)
            if not dest_file.exists():
                shutil.copyfile(src_file, dest_file)
                created.append(str(dest_file.relative_to(repo_root)))

    return created


def main() -> int:
    repo_root = Path(__file__).resolve().parent.parent
    created = bootstrap(repo_root)
    print(json.dumps({"status": "ok", "created": created}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
