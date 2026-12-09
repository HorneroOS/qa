#!/usr/bin/env python3
"""Reject new raw binary/log evidence commits under docs/evidence/runs/ (qa#99)."""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

ALLOWLIST_REL = Path("docs/evidence/legacy-binary-allowlist.txt")
RUNS_PREFIX = "docs/evidence/runs/"
FORBIDDEN_SUFFIXES = frozenset({".png", ".log", ".stderr", ".html", ".mkv", ".mp4", ".webm"})
MAX_NEW_BYTES = 50 * 1024


def load_allowlist(repo_root: Path) -> set[str]:
    allowlist_path = repo_root / ALLOWLIST_REL
    if not allowlist_path.is_file():
        return set()
    return {
        line.strip()
        for line in allowlist_path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    }


def _git_paths(repo_root: Path, *, staged: bool) -> list[str]:
    if staged:
        cmd = [
            "git",
            "-C",
            str(repo_root),
            "diff",
            "--cached",
            "--name-only",
            "--diff-filter=ACMR",
            "--",
            RUNS_PREFIX,
        ]
    else:
        cmd = ["git", "-C", str(repo_root), "ls-files", "--", RUNS_PREFIX]
    res = subprocess.run(cmd, check=True, capture_output=True, text=True)
    return [line for line in res.stdout.splitlines() if line]


def find_evidence_bloat(repo_root: Path, *, staged: bool = False) -> list[str]:
    """Return human-readable violation messages for disallowed evidence blobs."""
    allowlist = load_allowlist(repo_root)
    violations: list[str] = []
    for rel_path in _git_paths(repo_root, staged=staged):
        if rel_path in allowlist:
            continue
        path = repo_root / rel_path
        suffix = path.suffix.lower()
        if suffix in FORBIDDEN_SUFFIXES:
            violations.append(
                f"{rel_path}: raw {suffix} evidence under {RUNS_PREFIX} must be offloaded to R2 "
                "(commit artifact_digests.json only)"
            )
            continue
        if path.is_file() and path.stat().st_size > MAX_NEW_BYTES:
            violations.append(
                f"{rel_path}: {path.stat().st_size} bytes exceeds {MAX_NEW_BYTES} byte limit under "
                f"{RUNS_PREFIX}; offload binary artifacts and commit artifact_digests.json"
            )
    return violations


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--staged",
        action="store_true",
        help="Check staged git index additions/modifications (pre-commit mode).",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path(__file__).resolve().parents[1],
        help="Repository root directory.",
    )
    args = parser.parse_args(argv)
    violations = find_evidence_bloat(args.repo_root, staged=args.staged)
    if not violations:
        return 0
    for item in violations:
        print(f"ERROR: {item}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
