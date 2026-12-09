#!/usr/bin/env python3
"""Safe cross-host directory pack/verify/unpack tool for non-Git project transfers.

Standard-library only (Python 3.10+), works identically on Windows, WSL, Linux, and macOS.
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import io
import json
import os
import posixpath
import re
import stat
import sys
import tarfile
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_EXCLUDED_DIRS = frozenset(
    {
        "node_modules",
        ".venv",
        "venv",
        "env",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".tox",
        ".nox",
        ".turbo",
        ".parcel-cache",
        ".next",
        ".nuxt",
        "target",
    }
)

DEFAULT_EXCLUDED_FILES = frozenset(
    {
        ".DS_Store",
        "Thumbs.db",
    }
)

SAFE_ENV_TEMPLATES = frozenset(
    {
        ".env.example",
        ".env.sample",
        ".env.template",
        ".env.dist",
    }
)

SECRET_PARENT_DIRS = frozenset(
    {
        ".ssh",
        ".aws",
        ".gnupg",
        ".kube",
        "secrets",
        ".secrets",
    }
)

SECRET_FILE_PATTERNS = (
    ".env",
    ".env.*",
    "*.env",
    "*.pem",
    "*.key",
    "*.p8",
    "*.p12",
    "*.pfx",
    "*.ppk",
    "*.jks",
    "*.keystore",
    "*.kdbx",
    "*.ovpn",
    "*.gpg",
    "*.asc",
    "*.agekey",
    "*.tfstate",
    "*.tfstate.*",
    "*.tfvars",
    "*.secret",
    "secrets.*",
    "id_rsa",
    "id_rsa.*",
    "id_ed25519",
    "id_ed25519.*",
    "id_ecdsa",
    "id_ecdsa.*",
    "id_dsa",
    "id_dsa.*",
    ".npmrc",
    ".pypirc",
    ".netrc",
    ".pgpass",
    ".htpasswd",
    ".git-credentials",
    "credentials",
    "*credentials*",
    "*service-account*.json",
    "kubeconfig",
)

WINDOWS_RESERVED_NAMES = frozenset(
    {
        "con",
        "prn",
        "aux",
        "nul",
        *(f"com{i}" for i in range(1, 10)),
        *(f"lpt{i}" for i in range(1, 10)),
    }
)

T3_ATTACHMENT_RECOMMENDED_MAX_BYTES = 25 * 1024 * 1024  # 25 MiB
DEFAULT_MAX_UNPACK_FILES = 100_000
DEFAULT_MAX_UNPACK_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB
FILE_ATTRIBUTE_REPARSE_POINT = 0x0400


def detect_executable(path: Path, st_mode: int) -> bool:
    if os.name == "nt":
        return False
    if not (st_mode & stat.S_IXUSR):
        return False
    # WSL drvfs (/mnt/c, etc.) reports 0o777 for every regular file; require shebang or .sh there.
    if (st_mode & 0o777) == 0o777:
        if path.suffix.lower() == ".sh":
            return True
        try:
            with path.open("rb") as fh:
                return fh.read(2) == b"#!"
        except OSError:
            return False
    return True


def is_reparse_or_symlink(path: Path) -> bool:
    if path.is_symlink():
        return True
    is_junction_fn = getattr(path, "is_junction", None)
    if callable(is_junction_fn) and is_junction_fn():
        return True
    try:
        st = os.lstat(path)
    except OSError:
        return True
    file_attrs = getattr(st, "st_file_attributes", 0)
    return bool(file_attrs & FILE_ATTRIBUTE_REPARSE_POINT)


def is_secret_relpath(rel_posix: str) -> bool:
    parts = [p.lower() for p in rel_posix.split("/") if p]
    if not parts:
        return False
    name = parts[-1]
    parents = parts[:-1]

    if name in SAFE_ENV_TEMPLATES or name.endswith(
        (".pub", ".example", ".sample", ".template", ".dist")
    ):
        return False
    if parts[:2] == [".git", "config"] or parts[:2] == [".git", "credentials"]:
        return True
    if parts[:2] == [".docker", "config.json"]:
        return True
    if any(p in SECRET_PARENT_DIRS for p in parents):
        return True
    return any(fnmatch.fnmatch(name, pat) for pat in SECRET_FILE_PATTERNS)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def to_rel_posix(root: Path, target: Path) -> str:
    rel = target.relative_to(root)
    return "/".join(rel.parts)


def matches_extra_excludes(rel_posix: str, name: str, patterns: list[str]) -> bool:
    return any(fnmatch.fnmatch(rel_posix, pat) or fnmatch.fnmatch(name, pat) for pat in patterns)


def validate_safe_relpath(member_name: str, *, allow_dot: bool = False) -> str:
    if not member_name or "\x00" in member_name:
        raise ValueError(f"Invalid empty or NUL path: {member_name!r}")
    if any(ord(ch) < 32 for ch in member_name):
        raise ValueError(f"Control character in path rejected: {member_name!r}")
    if "\\" in member_name:
        raise ValueError(f"Backslash path separator rejected: {member_name!r}")

    stripped = member_name
    while stripped.startswith("./"):
        stripped = stripped[2:]
    if stripped in ("", "."):
        if allow_dot:
            return "."
        raise ValueError(f"Dot root entry rejected: {member_name!r}")

    if stripped.startswith("/") or ":" in stripped:
        raise ValueError(f"Absolute, drive-prefixed, or colon/ADS path rejected: {member_name!r}")

    norm = posixpath.normpath(stripped)
    if norm in (".", "..") or norm.startswith("../") or "/../" in f"/{norm}/":
        raise ValueError(f"Path traversal rejected: {member_name!r}")

    for seg in norm.split("/"):
        if seg in ("", ".", ".."):
            raise ValueError(f"Invalid path segment in {member_name!r}")
        if seg.endswith((".", " ")):
            raise ValueError(f"Trailing dot or space rejected for Windows safety: {member_name!r}")
        stem = seg.split(".", 1)[0].lower()
        if stem in WINDOWS_RESERVED_NAMES:
            raise ValueError(f"Windows reserved device name rejected: {member_name!r}")
    return norm


def scan_directory(
    src: Path,
    *,
    include_git: bool = False,
    extra_excludes: list[str] | None = None,
    ignore_subtree: Path | None = None,
) -> dict[str, Any]:
    src = src.resolve()
    if not src.is_dir():
        raise ValueError(f"Source directory does not exist: {src}")

    resolved_ignore = ignore_subtree.resolve() if ignore_subtree is not None else None
    extra = extra_excludes or []
    included_files: list[dict[str, Any]] = []
    empty_dirs: list[str] = []
    secret_candidates: list[str] = []
    skipped_dirs: list[str] = []
    skipped_links: list[str] = []
    total_bytes = 0

    for current_root, dirs, files in os.walk(src, topdown=True, followlinks=False):
        cur_path = Path(current_root)
        kept_dirs: list[str] = []
        for d in sorted(dirs):
            d_path = cur_path / d
            rel_d = to_rel_posix(src, d_path)
            if is_reparse_or_symlink(d_path):
                skipped_links.append(rel_d)
                continue
            if resolved_ignore is not None and d_path.resolve() == resolved_ignore:
                skipped_dirs.append(rel_d)
                continue
            if d == ".git" and not include_git:
                skipped_dirs.append(rel_d)
                continue
            if rel_d == ".git/hooks":
                skipped_dirs.append(rel_d)
                continue
            if d in DEFAULT_EXCLUDED_DIRS or matches_extra_excludes(rel_d, d, extra):
                skipped_dirs.append(rel_d)
                continue
            validate_safe_relpath(rel_d)
            kept_dirs.append(d)
        dirs[:] = kept_dirs

        kept_regular_files = 0
        for f in sorted(files):
            f_path = cur_path / f
            rel_f = to_rel_posix(src, f_path)
            if is_reparse_or_symlink(f_path):
                skipped_links.append(rel_f)
                continue
            if f in DEFAULT_EXCLUDED_FILES or matches_extra_excludes(rel_f, f, extra):
                continue
            st = f_path.stat()
            if not stat.S_ISREG(st.st_mode):
                continue
            norm_f = validate_safe_relpath(rel_f)
            is_secret = is_secret_relpath(norm_f)
            if is_secret:
                secret_candidates.append(norm_f)
            included_files.append(
                {
                    "path": norm_f,
                    "size": st.st_size,
                    "is_executable": detect_executable(f_path, st.st_mode),
                    "is_secret_candidate": is_secret,
                }
            )
            total_bytes += st.st_size
            kept_regular_files += 1

        if cur_path != src and not kept_dirs and kept_regular_files == 0:
            empty_dirs.append(validate_safe_relpath(to_rel_posix(src, cur_path)))

    seen_lower: dict[str, str] = {}
    for entry in included_files:
        key = entry["path"].lower()
        if key in seen_lower and seen_lower[key] != entry["path"]:
            raise ValueError(
                f"Case-colliding paths cannot be safely unpacked across platforms: "
                f"{seen_lower[key]!r} vs {entry['path']!r}"
            )
        seen_lower[key] = entry["path"]

    recommended_transport = (
        "t3-attachment-or-ssh"
        if total_bytes <= T3_ATTACHMENT_RECOMMENDED_MAX_BYTES
        else "ssh-rsync-or-scp"
    )
    return {
        "source_name": src.name,
        "git_included": include_git,
        "file_count": len(included_files),
        "empty_dir_count": len(empty_dirs),
        "total_uncompressed_bytes": total_bytes,
        "secret_candidates": secret_candidates,
        "skipped_dirs": skipped_dirs,
        "skipped_links": skipped_links,
        "recommended_transport": recommended_transport,
        "empty_dirs": empty_dirs,
        "files": included_files,
    }


def sanitize_slug(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", raw.strip()).strip("-.")
    return cleaned or "project-transfer"


def cmd_scan(args: argparse.Namespace) -> int:
    report = scan_directory(
        Path(args.src),
        include_git=args.include_git,
        extra_excludes=args.extra_exclude,
    )
    summary = {k: v for k, v in report.items() if k not in ("files", "empty_dirs")}
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def cmd_pack(args: argparse.Namespace) -> int:
    src = Path(args.src).resolve()
    out_dir = Path(args.out_dir).resolve()
    report = scan_directory(
        src,
        include_git=args.include_git,
        extra_excludes=args.extra_exclude,
        ignore_subtree=out_dir if src in out_dir.parents else None,
    )

    secrets = report["secret_candidates"]
    if secrets and not (args.exclude_secrets or args.allow_secrets):
        print(
            json.dumps(
                {
                    "error": "secret_candidates_detected",
                    "message": (
                        "Secret-like files were found. Present the list to the user and re-run with "
                        "--exclude-secrets to omit them or --allow-secrets if explicitly approved."
                    ),
                    "secret_candidates": secrets,
                },
                ensure_ascii=False,
                indent=2,
            ),
            file=sys.stderr,
        )
        return 2

    slug = sanitize_slug(args.name or src.name)
    out_dir.mkdir(parents=True, exist_ok=True)
    archive_path = out_dir / f"{slug}.tar.gz"
    manifest_path = out_dir / f"{slug}.manifest.json"
    tmp_archive = out_dir / f".{slug}.{os.getpid()}.tar.gz.part"
    tmp_manifest = out_dir / f".{slug}.{os.getpid()}.manifest.json.part"

    manifest_files: list[dict[str, Any]] = []
    excluded_secrets: list[str] = []
    packed_bytes = 0

    try:
        with tarfile.open(tmp_archive, mode="w:gz", format=tarfile.PAX_FORMAT) as tf:
            for rel_dir in report["empty_dirs"]:
                d_info = tarfile.TarInfo(name=rel_dir)
                d_info.type = tarfile.DIRTYPE
                d_info.mode = 0o755
                d_info.mtime = 0
                tf.addfile(d_info)

            for entry in report["files"]:
                rel_path = validate_safe_relpath(entry["path"])
                if entry["is_secret_candidate"] and args.exclude_secrets:
                    excluded_secrets.append(rel_path)
                    continue

                full_path = src / Path(*rel_path.split("/"))
                file_hash = sha256_file(full_path)
                st = full_path.stat()
                if entry["is_secret_candidate"]:
                    mode = 0o600
                elif entry["is_executable"]:
                    mode = 0o755
                else:
                    mode = 0o644

                info = tarfile.TarInfo(name=rel_path)
                info.size = st.st_size
                info.mtime = int(st.st_mtime)
                info.mode = mode
                info.uid = 0
                info.gid = 0
                info.uname = ""
                info.gname = ""
                with full_path.open("rb") as fh:
                    tf.addfile(info, fh)

                manifest_files.append(
                    {
                        "path": rel_path,
                        "size": st.st_size,
                        "sha256": file_hash,
                        "mode": oct(mode),
                        "secret_candidate": bool(entry["is_secret_candidate"]),
                    }
                )
                packed_bytes += st.st_size

        archive_size = tmp_archive.stat().st_size
        archive_hash = sha256_file(tmp_archive)
        secret_policy = (
            "none_detected"
            if not secrets
            else ("excluded" if args.exclude_secrets else "allowed")
        )
        recommended_transport = (
            "t3-attachment"
            if archive_size <= T3_ATTACHMENT_RECOMMENDED_MAX_BYTES
            else "ssh-rsync-or-scp"
        )

        manifest = {
            "schema_version": 1,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "project_slug": slug,
            "git_included": bool(args.include_git),
            "archive_name": archive_path.name,
            "archive_size_bytes": archive_size,
            "archive_sha256": archive_hash,
            "file_count": len(manifest_files),
            "empty_dirs": report["empty_dirs"],
            "total_uncompressed_bytes": packed_bytes,
            "secret_policy": secret_policy,
            "excluded_secrets": excluded_secrets,
            "skipped_dirs": report["skipped_dirs"],
            "skipped_links": report["skipped_links"],
            "recommended_transport": recommended_transport,
            "files": manifest_files,
        }
        tmp_manifest.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp_archive, archive_path)
        os.replace(tmp_manifest, manifest_path)
    finally:
        if tmp_archive.exists():
            tmp_archive.unlink()
        if tmp_manifest.exists():
            tmp_manifest.unlink()

    print(
        json.dumps(
            {
                "status": "packed",
                "archive_path": str(archive_path),
                "manifest_path": str(manifest_path),
                "archive_size_bytes": archive_size,
                "archive_sha256": archive_hash,
                "file_count": len(manifest_files),
                "empty_dir_count": len(report["empty_dirs"]),
                "secret_policy": secret_policy,
                "excluded_secrets": excluded_secrets,
                "recommended_transport": recommended_transport,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def verify_archive_against_manifest(archive_path: Path, manifest_path: Path) -> dict[str, Any]:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    actual_size = archive_path.stat().st_size
    actual_sha256 = sha256_file(archive_path)
    if actual_size != manifest["archive_size_bytes"]:
        raise ValueError(
            f"Archive size mismatch: expected {manifest['archive_size_bytes']}, got {actual_size}"
        )
    if actual_sha256 != manifest["archive_sha256"]:
        raise ValueError(
            f"Archive SHA-256 mismatch: expected {manifest['archive_sha256']}, got {actual_sha256}"
        )
    return manifest


def cmd_verify(args: argparse.Namespace) -> int:
    archive_path = Path(args.archive).resolve()
    manifest_path = Path(args.manifest).resolve()
    manifest = verify_archive_against_manifest(archive_path, manifest_path)
    print(
        json.dumps(
            {
                "status": "verified",
                "archive_path": str(archive_path),
                "archive_sha256": manifest["archive_sha256"],
                "file_count": manifest["file_count"],
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def ensure_no_symlink_ancestors(dest_dir: Path, target_path: Path) -> None:
    current = dest_dir
    if current.exists() and is_reparse_or_symlink(current):
        raise ValueError(f"Destination root itself is a symlink/reparse point: {current}")
    for part in target_path.relative_to(dest_dir).parts[:-1]:
        current = current / part
        if current.exists() and is_reparse_or_symlink(current):
            raise ValueError(f"Existing symlink/junction ancestor in destination rejected: {current}")


def cmd_unpack(args: argparse.Namespace) -> int:
    archive_path = Path(args.archive).resolve()
    if Path(args.dest).exists() and is_reparse_or_symlink(Path(args.dest)):
        raise ValueError(f"Destination path is a symlink/junction: {args.dest}")
    dest_dir = Path(args.dest).resolve()
    manifest: dict[str, Any] | None = None
    expected_by_path: dict[str, dict[str, Any]] = {}

    if args.manifest:
        manifest = verify_archive_against_manifest(archive_path, Path(args.manifest).resolve())
        for item in manifest["files"]:
            norm_item = validate_safe_relpath(item["path"])
            expected_by_path[norm_item] = item

    if dest_dir.exists():
        if not dest_dir.is_dir():
            raise ValueError(f"Destination exists and is not a directory: {dest_dir}")
        if any(dest_dir.iterdir()) and not args.overwrite:
            raise ValueError(
                f"Destination directory is not empty: {dest_dir} (pass --overwrite if intentional)"
            )

    with tarfile.open(archive_path, mode="r:gz") as tf:
        members = tf.getmembers()
        if len(members) > args.max_files:
            raise ValueError(f"Archive member count {len(members)} exceeds --max-files {args.max_files}")

        validated: list[tuple[tarfile.TarInfo, str, Path]] = []
        seen_lower: dict[str, str] = {}
        total_unpacked_bytes = 0

        for member in members:
            norm = validate_safe_relpath(member.name, allow_dot=True)
            if norm == ".":
                if member.isdir():
                    continue
                raise ValueError("Archive root '.' is not a directory")
            if not (member.isfile() or member.isdir()):
                raise ValueError(
                    f"Unsupported non-regular tar entry rejected (symlinks/devices disallowed): {member.name!r}"
                )
            if member.isfile():
                if member.size < 0:
                    raise ValueError(f"Negative member size rejected: {member.name!r}")
                total_unpacked_bytes += member.size
                if total_unpacked_bytes > args.max_bytes:
                    raise ValueError(
                        f"Total uncompressed size exceeds --max-bytes {args.max_bytes}"
                    )
                lower_key = norm.lower()
                if lower_key in seen_lower and seen_lower[lower_key] != norm:
                    raise ValueError(
                        f"Case-colliding archive entries rejected: {seen_lower[lower_key]!r} vs {norm!r}"
                    )
                seen_lower[lower_key] = norm

            raw_target = dest_dir / Path(*norm.split("/"))
            ensure_no_symlink_ancestors(dest_dir, raw_target)
            if raw_target.exists() and is_reparse_or_symlink(raw_target):
                raise ValueError(f"Refusing to overwrite symlink/junction target: {raw_target}")
            resolved_target = raw_target.resolve()
            if resolved_target != dest_dir and dest_dir not in resolved_target.parents:
                raise ValueError(f"Archive entry escapes destination root: {member.name!r}")
            validated.append((member, norm, raw_target))

        if manifest is not None:
            archive_file_paths = {norm for m, norm, _ in validated if m.isfile()}
            if archive_file_paths != set(expected_by_path.keys()):
                raise ValueError("Archive file list does not match manifest file list")

        dest_dir.mkdir(parents=True, exist_ok=True)
        extracted_count = 0
        for member, norm, target_path in validated:
            if member.isdir():
                target_path.mkdir(parents=True, exist_ok=True)
                continue

            target_path.parent.mkdir(parents=True, exist_ok=True)
            src_stream = tf.extractfile(member)
            if src_stream is None:
                raise ValueError(f"Could not read regular file stream from archive: {member.name!r}")

            digest = hashlib.sha256()
            written = 0
            fd, tmp_name = tempfile.mkstemp(
                prefix=".unpack-",
                dir=str(target_path.parent),
            )
            tmp_path = Path(tmp_name)
            try:
                with io.FileIO(fd, "wb") as out_fh, src_stream:
                    for chunk in iter(lambda: src_stream.read(1024 * 1024), b""):
                        written += len(chunk)
                        if written > member.size:
                            raise ValueError(f"Archive member {norm!r} exceeded declared size")
                        digest.update(chunk)
                        out_fh.write(chunk)

                if written != member.size:
                    raise ValueError(f"Archive member {norm!r} truncated ({written} != {member.size})")

                if manifest is not None:
                    expected_item = expected_by_path[norm]
                    if digest.hexdigest() != expected_item["sha256"]:
                        raise ValueError(
                            f"File SHA-256 mismatch before commit for {norm}: "
                            f"expected {expected_item['sha256']}, got {digest.hexdigest()}"
                        )

                if is_secret_relpath(norm) or (member.mode & 0o777) == 0o600:
                    os.chmod(tmp_path, 0o600)
                elif member.mode & 0o111:
                    os.chmod(tmp_path, 0o755)
                else:
                    os.chmod(tmp_path, 0o644)

                os.replace(tmp_path, target_path)
            finally:
                if tmp_path.exists():
                    tmp_path.unlink()

            extracted_count += 1

    print(
        json.dumps(
            {
                "status": "unpacked",
                "dest": str(dest_dir),
                "extracted_files": extracted_count,
                "manifest_verified": manifest is not None,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Safe cross-host pack/verify/unpack CLI for non-Git project transfers."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_scan = sub.add_parser("scan", help="Dry-run scan for size, excluded caches, and secret files")
    p_scan.add_argument("src", help="Source directory to scan")
    p_scan.add_argument(
        "--include-git",
        action="store_true",
        help="Include .git directory (excluded by default; .git/hooks is always excluded)",
    )
    p_scan.add_argument(
        "--extra-exclude",
        action="append",
        default=[],
        help="Additional glob pattern to exclude (repeatable)",
    )
    p_scan.set_defaults(func=cmd_scan)

    p_pack = sub.add_parser("pack", help="Pack directory into .tar.gz + SHA-256 manifest.json")
    p_pack.add_argument("src", help="Source directory to pack")
    p_pack.add_argument("--out-dir", required=True, help="Output staging directory")
    p_pack.add_argument("--name", help="Archive base slug (defaults to source folder name)")
    p_pack.add_argument(
        "--include-git",
        action="store_true",
        help="Include .git directory (excluded by default; .git/hooks is always excluded)",
    )
    p_pack.add_argument(
        "--extra-exclude",
        action="append",
        default=[],
        help="Additional glob pattern to exclude (repeatable)",
    )
    sec_group = p_pack.add_mutually_exclusive_group()
    sec_group.add_argument(
        "--exclude-secrets",
        action="store_true",
        help="Omit detected secret-like files (.env, *.key, *.pem, .ssh/*, etc.)",
    )
    sec_group.add_argument(
        "--allow-secrets",
        action="store_true",
        help="Include detected secret-like files with 0600 mode (requires explicit user confirmation)",
    )
    p_pack.set_defaults(func=cmd_pack)

    p_verify = sub.add_parser("verify", help="Verify archive size and SHA-256 against manifest")
    p_verify.add_argument("archive", help="Path to .tar.gz archive")
    p_verify.add_argument("--manifest", required=True, help="Path to .manifest.json")
    p_verify.set_defaults(func=cmd_verify)

    p_unpack = sub.add_parser("unpack", help="Safely unpack archive and verify per-file SHA-256")
    p_unpack.add_argument("archive", help="Path to .tar.gz archive")
    p_unpack.add_argument("--dest", required=True, help="Destination directory")
    p_unpack.add_argument("--manifest", help="Optional .manifest.json for full SHA-256 verification")
    p_unpack.add_argument(
        "--overwrite",
        action="store_true",
        help="Allow unpacking into a non-empty destination directory",
    )
    p_unpack.add_argument(
        "--max-files",
        type=int,
        default=DEFAULT_MAX_UNPACK_FILES,
        help=f"Maximum archive entries allowed (default: {DEFAULT_MAX_UNPACK_FILES})",
    )
    p_unpack.add_argument(
        "--max-bytes",
        type=int,
        default=DEFAULT_MAX_UNPACK_BYTES,
        help=f"Maximum total uncompressed bytes allowed (default: {DEFAULT_MAX_UNPACK_BYTES})",
    )
    p_unpack.set_defaults(func=cmd_unpack)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except Exception as exc:  # noqa: BLE001
        print(
            json.dumps({"error": type(exc).__name__, "message": str(exc)}, ensure_ascii=False),
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
