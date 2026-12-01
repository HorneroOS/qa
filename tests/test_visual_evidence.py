from __future__ import annotations

import json
from pathlib import Path

from hornero_qa.visual_evidence import ENVIRONMENT, SCHEMA, _png_info, _warnings, run_visual_evidence


def test_png_info_missing(tmp_path: Path) -> None:
    assert _png_info(tmp_path / "no.png") == {"exists": False}


def test_warnings_extracts_qml_errors() -> None:
    log = "ok\nWARN scene: something\nTypeError: boom\n"
    assert len(_warnings(log)) == 2


def test_missing_shell_is_inconclusive(tmp_path: Path) -> None:
    report = run_visual_evidence(tmp_path / "no-shell", tmp_path / "out")
    assert report["schema"] == SCHEMA
    assert report["environment"] == ENVIRONMENT
    assert report["verdict"] == "inconclusive"
    assert all(s["status"] == "inconclusive" for s in report["scenes"])
    saved = json.loads((tmp_path / "out/visual-evidence.json").read_text())
    assert saved["verdict"] == "inconclusive"
    # Honesty: limitations must forbid hardware claims.
    assert any("120 Hz" in x for x in report["limitations"])
