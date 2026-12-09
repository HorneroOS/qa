"""Tests for scripts/check-evidence-bloat.py (qa#99 CI/pre-commit bloat guard)."""

from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path
from types import ModuleType

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "check-evidence-bloat.py"


def _load_guard() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_evidence_bloat", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "qa@test"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "QA"], check=True)
    return repo


def test_real_repo_passes_evidence_bloat_guard() -> None:
    guard = _load_guard()
    assert guard.find_evidence_bloat(REPO_ROOT) == []


def test_guard_rejects_new_raw_png_and_log_and_allows_json_manifests(tmp_path: Path) -> None:
    guard = _load_guard()
    repo = _init_repo(tmp_path)
    run_dir = repo / "docs" / "evidence" / "runs" / "20261209T000000Z-demo-1"
    (run_dir / "screenshots").mkdir(parents=True)
    (run_dir / "logs").mkdir(parents=True)
    (repo / "docs" / "evidence" / "legacy-binary-allowlist.txt").write_text(
        "docs/evidence/runs/legacy-run/screenshots/001.png\n", encoding="utf-8"
    )
    (run_dir / "run.json").write_text('{"schema":"hornero.qa.run/1"}\n', encoding="utf-8")
    (run_dir / "artifact_digests.json").write_text(
        '{"schema":"hornero.qa.artifact-digests/1","artifacts":{}}\n', encoding="utf-8"
    )
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)

    # Pure JSON manifests pass both ls-files and staged checks.
    assert guard.find_evidence_bloat(repo) == []
    assert guard.find_evidence_bloat(repo, staged=True) == []

    # Allowlisted legacy binary passes even if present.
    legacy = repo / "docs" / "evidence" / "runs" / "legacy-run" / "screenshots" / "001.png"
    legacy.parent.mkdir(parents=True)
    legacy.write_bytes(b"PNG")
    subprocess.run(["git", "-C", str(repo), "add", str(legacy.relative_to(repo))], check=True)
    assert guard.find_evidence_bloat(repo) == []

    # New raw PNG or log under docs/evidence/runs/ is rejected in both modes.
    bad_png = run_dir / "screenshots" / "001-new.png"
    bad_log = run_dir / "logs" / "serial.log"
    bad_png.write_bytes(b"PNG")
    bad_log.write_text("boot\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)

    violations = guard.find_evidence_bloat(repo)
    assert len(violations) == 2
    assert any("001-new.png" in v for v in violations)
    assert any("serial.log" in v for v in violations)
    assert len(guard.find_evidence_bloat(repo, staged=True)) == 2
    assert guard.main(["--repo-root", str(repo)]) == 1
