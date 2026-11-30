from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from hornero_qa.evidence import Bundle
from hornero_qa.media import MediaError, export
from tests.conftest import SavePng, desktop

SCENARIO = "id: smoke/x\npurpose: p\ninstruction: i\nmedia: [desktop]\nproof: []\n"


def _bundle(tmp_path: Path, save_png: SavePng, run_id: str, verdict: str) -> Path:
    meta = {"scenario": "smoke/x", "product": {"shell_sha": "abc"}}
    b = Bundle.create(tmp_path / "runs", run_id, meta, SCENARIO)
    b.screenshot(save_png(desktop(), "a.png"), "desktop")
    b.screenshot(save_png(desktop(seed=3), "b.png"), "debug-only")
    b.finish({"verdict": verdict})
    return b.root


def test_exports_only_listed_media_with_provenance(tmp_path: Path, save_png: SavePng) -> None:
    root = _bundle(tmp_path, save_png, "r1", "pass")
    manifest = export([root], tmp_path / "out")
    assert [i["file"] for i in manifest["items"]] == ["smoke/x/desktop.png"]
    item = manifest["items"][0]
    assert item["product"] == {"shell_sha": "abc"} and item["run_id"] == "r1"
    side = json.loads((tmp_path / "out/smoke/x/desktop.json").read_text())
    assert side["sha256"] == item["sha256"]
    assert json.loads((tmp_path / "out/manifest.json").read_text())["schema"] == "hornero.qa.media/1"


def test_refuses_failed_runs_and_tampered_frames(tmp_path: Path, save_png: SavePng) -> None:
    with pytest.raises(MediaError, match="only passing runs"):
        export([_bundle(tmp_path, save_png, "r2", "fail")], tmp_path / "o2")
    root = _bundle(tmp_path, save_png, "r3", "pass")
    shot = next((root / "screenshots").glob("*-desktop.png"))
    shot.write_bytes(shot.read_bytes() + b"x")
    with pytest.raises(MediaError, match="sha256"):
        export([root], tmp_path / "o3")


def test_refuses_two_runs_of_one_scenario(tmp_path: Path, save_png: SavePng) -> None:
    a = _bundle(tmp_path, save_png, "r4", "pass")
    b = _bundle(tmp_path, save_png, "r5", "pass")
    with pytest.raises(MediaError, match="exported twice"):
        export([a, b], tmp_path / "o4")


REC_SCENARIO = (
    "id: flows/rec-sidecar\npurpose: p\ninstruction: i\nmedia: []\nproof: []\n"
    "record:\n  enabled: true\n  profile: youtube-fhd\n  fps: 60\n"
)


def _rec_bundle(tmp_path: Path, run_id: str, sidecar: str | None) -> Path:
    meta = {"scenario": "flows/rec-sidecar", "product": {}}
    b = Bundle.create(tmp_path / "runs", run_id, meta, REC_SCENARIO)
    rec_dir = b.root / "recordings"
    rec_dir.mkdir(parents=True, exist_ok=True)
    payload = b"matroska-sidecar-test"
    (rec_dir / "probe.mkv").write_bytes(payload)
    if sidecar == "valid":
        digest = hashlib.sha256(payload).hexdigest()
        (rec_dir / "probe.json").write_text(json.dumps({"sha256": digest}), encoding="utf-8")
    elif sidecar == "corrupt":
        (rec_dir / "probe.json").write_text("{corrupt", encoding="utf-8")
    b.finish({"verdict": "pass"})
    return b.root


def test_recording_export_requires_sidecar(tmp_path: Path) -> None:
    root = _rec_bundle(tmp_path, "rec1", sidecar=None)
    with pytest.raises(MediaError, match="missing provenance sidecar"):
        export([root], tmp_path / "o5")


def test_recording_export_rejects_corrupt_sidecar(tmp_path: Path) -> None:
    root = _rec_bundle(tmp_path, "rec2", sidecar="corrupt")
    with pytest.raises(MediaError, match="corrupt sidecar"):
        export([root], tmp_path / "o6")


def test_recording_export_with_valid_sidecar(tmp_path: Path) -> None:
    root = _rec_bundle(tmp_path, "rec3", sidecar="valid")
    manifest = export([root], tmp_path / "o7")
    assert manifest["recordings"][0]["file"] == "flows/rec-sidecar/probe.mkv"
    assert (tmp_path / "o7/flows/rec-sidecar/probe.json").is_file()
