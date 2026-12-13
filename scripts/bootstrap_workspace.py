#!/usr/bin/env python3
"""Idempotently initialize gitignored site-local workspace/ from templates/."""

from __future__ import annotations

import argparse
import json
import os
import shutil
from pathlib import Path

WORKSPACE_SUBDIRS = (
    "registry",
    "ops",
    "ops/decisions-inbox",
    "notes",
    "staging",
    "memory",
    "routines",
    "skills",
)


def resolve_workspace_dir(repo_root: Path, override: Path | None = None) -> Path:
    if override is not None:
        return override.resolve()
    env_dir = os.environ.get("IRIS_WORKSPACE_DIR", "").strip()
    if env_dir:
        return Path(env_dir).resolve()
    return repo_root / "workspace"


def _iter_template_files(templates_dir: Path) -> list[Path]:
    files = list(templates_dir.rglob("*.md"))
    gitignore = templates_dir / ".gitignore"
    if gitignore.is_file():
        files.append(gitignore)
    return sorted(set(files))


def _display_path(target: Path, repo_root: Path) -> str:
    try:
        return str(target.relative_to(repo_root))
    except ValueError:
        return str(target)


def bootstrap(repo_root: Path, workspace_dir: Path | None = None) -> list[str]:
    templates_dir = repo_root / "templates"
    ws_dir = workspace_dir if workspace_dir is not None else repo_root / "workspace"
    created: list[str] = []

    for sub in WORKSPACE_SUBDIRS:
        target_sub = ws_dir / sub
        if not target_sub.exists():
            target_sub.mkdir(parents=True, exist_ok=True)
            created.append(_display_path(target_sub, repo_root))

    if templates_dir.is_dir():
        for src_file in _iter_template_files(templates_dir):
            rel = src_file.relative_to(templates_dir)
            dest_file = ws_dir / rel
            dest_file.parent.mkdir(parents=True, exist_ok=True)
            if not dest_file.exists():
                shutil.copyfile(src_file, dest_file)
                created.append(_display_path(dest_file, repo_root))

    return created


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, default=None, help="Target workspace directory (defaults to IRIS_WORKSPACE_DIR or ./workspace)")
    args = parser.parse_args(argv)
    repo_root = Path(__file__).resolve().parent.parent
    ws_dir = resolve_workspace_dir(repo_root, args.workspace)
    created = bootstrap(repo_root, ws_dir)
    print(json.dumps({"status": "ok", "workspace": str(ws_dir), "created": created}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
