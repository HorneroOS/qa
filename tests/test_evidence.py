from __future__ import annotations

import hashlib
import io
import json
import urllib.error
from pathlib import Path
from typing import Any

import pytest
import yaml
from PIL import Image

from hornero_qa.cli import main
from hornero_qa.evidence import (
    ARTIFACT_DIGESTS_SCHEMA,
    Bundle,
    EvidenceStorageError,
    LocalMirrorStorage,
    R2Config,
    R2Storage,
    build_artifact_digests,
    fetch_bundle_artifacts,
    load_artifact_digests,
    load_bundle,
    offload_bundle,
    sha256_file,
)
from hornero_qa.gaming_gate import evaluate as evaluate_gaming_gate
from hornero_qa.report import write_report
from hornero_qa.studio_gate import bundle_digest
from hornero_qa.studio_gate import evaluate as evaluate_studio_gate
from tests.conftest import SavePng, desktop


def test_bundle_roundtrip(tmp_path: Path, save_png: SavePng) -> None:
    meta = {"scenario": "smoke/x", "product": {"shell_sha": "abc"}, "environment": {"engine": "native"}}
    b = Bundle.create(tmp_path / "runs", "r1", meta, "id: smoke/x\n")
    b.action("key", value="super+d")
    b.assertion({"kind": "probe", "ok": True, "where": "proof 0", "detail": "ok"})
    shot = b.screenshot(save_png(desktop(), "f.png"), "desktop")
    b.finish({"verdict": "pass", "class": None})

    side = json.loads(shot.with_suffix(".json").read_text())
    assert side["schema"] == "hornero.qa.screenshot/1"
    assert side["product"] == {"shell_sha": "abc"} and side["run_id"] == "r1"
    assert len(side["sha256"]) == 64
    assert side["environment"]["captured_resolution"] == "320x200"

    loaded = load_bundle(b.root)
    assert loaded["run"]["schema"] == "hornero.qa.run/1"
    assert loaded["result"]["verdict"] == "pass"
    assert loaded["actions"][0]["kind"] == "key"
    assert loaded["screenshots"] == ["001-desktop.png"]
    assert loaded["artifact_digests"] is None

    html = write_report(b.root).read_text()
    assert "PASS" in html and "001-desktop.png" in html and "<script" not in html


def test_report_escapes(tmp_path: Path) -> None:
    b = Bundle.create(tmp_path, "r2", {"scenario": "<x>", "instruction": "<script>alert(1)</script>"}, "")
    b.finish({"verdict": "fail", "reason": "<img onerror=1>"})
    html = write_report(b.root).read_text()
    assert "<script>alert" not in html and "&lt;img onerror=1&gt;" in html


def test_offload_and_fetch_roundtrip_with_local_mirror(tmp_path: Path, save_png: SavePng) -> None:
    b = Bundle.create(tmp_path / "runs", "r-offload", {"scenario": "smoke/x"}, "id: smoke/x\n")
    shot = b.screenshot(save_png(desktop(), "shot.png"), "desktop")
    log = b.root / "logs" / "serial.log"
    log.write_text("boot ok\n", encoding="utf-8")
    b.finish({"verdict": "pass", "class": None})
    write_report(b.root)

    expected_shot_sha = sha256_file(shot)
    expected_log_sha = sha256_file(log)
    mirror = LocalMirrorStorage(tmp_path / "mirror", base_url="https://qa-evidence.horneroos.com")

    manifest = offload_bundle(b.root, mirror, prune_local=True)
    assert manifest["schema"] == ARTIFACT_DIGESTS_SCHEMA
    assert manifest["run_id"] == "r-offload"
    assert not shot.exists()
    assert not log.exists()
    assert shot.with_suffix(".json").is_file()  # sidecars stay in git
    assert (b.root / "artifact_digests.json").is_file()

    digests = load_artifact_digests(b.root)
    assert digests is not None
    assert digests["screenshots/001-desktop.png"]["sha256"] == expected_shot_sha
    assert digests["screenshots/001-desktop.png"]["url"].startswith(
        "https://qa-evidence.horneroos.com/blobs/"
    )
    assert digests["logs/serial.log"]["sha256"] == expected_log_sha

    # Fetching restores exact content and verifies SHA-256.
    restored = fetch_bundle_artifacts(b.root, storage=mirror)
    assert shot in restored and log in restored and (b.root / "report.html") in restored
    assert sha256_file(shot) == expected_shot_sha
    assert sha256_file(log) == expected_log_sha

    # Regenerating report without local binary files renders clickable remote URLs.
    shot.unlink()
    log.unlink()
    html = write_report(b.root).read_text(encoding="utf-8")
    assert digests["screenshots/001-desktop.png"]["url"] in html
    assert digests["logs/serial.log"]["url"] in html


def test_fetch_rejects_digest_mismatch(tmp_path: Path, save_png: SavePng) -> None:
    b = Bundle.create(tmp_path / "runs", "r-tamper", {"scenario": "smoke/x"}, "id: smoke/x\n")
    b.screenshot(save_png(desktop(), "shot.png"), "desktop")
    b.finish({"verdict": "pass", "class": None})

    mirror = LocalMirrorStorage(tmp_path / "mirror")
    offload_bundle(b.root, mirror, prune_local=True)
    # Tamper with mirrored object bytes.
    for obj in (tmp_path / "mirror").rglob("*.png"):
        obj.write_bytes(b"corrupted")

    with pytest.raises(EvidenceStorageError, match="SHA-256 mismatch"):
        fetch_bundle_artifacts(b.root, storage=mirror)


def test_r2_config_and_storage_sigv4_requests(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(EvidenceStorageError, match="HORNERO_QA_R2_ENDPOINT"):
        R2Config.from_env({})

    cfg = R2Config.from_env(
        {
            "HORNERO_QA_R2_ENDPOINT": "https://acct.r2.cloudflarestorage.com",
            "HORNERO_QA_R2_BUCKET": "hornero-qa",
            "HORNERO_QA_R2_ACCESS_KEY_ID": "AKIAEXAMPLE",
            "HORNERO_QA_R2_SECRET_ACCESS_KEY": "secret-key",
            "HORNERO_QA_R2_PUBLIC_BASE_URL": "https://qa-evidence.horneroos.com",
        }
    )
    storage = R2Storage(cfg)
    calls: list[tuple[str, str, dict[str, str], bytes | None]] = []

    class _Resp:
        def __init__(self, body: bytes = b"") -> None:
            self._body = body

        def read(self) -> bytes:
            return self._body

        def __enter__(self) -> _Resp:
            return self

        def __exit__(self, *_a: object) -> None:
            pass

    def fake_urlopen(req: Any, timeout: float = 30.0) -> _Resp:
        _ = timeout
        calls.append((req.get_method(), req.full_url, dict(req.header_items()), req.data))
        if req.get_method() == "HEAD":
            raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, None)  # type: ignore[arg-type]
        if req.get_method() == "GET":
            return _Resp(b"fetched-log-bytes")
        return _Resp()

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

    src = tmp_path / "serial.log"
    src.write_bytes(b"fetched-log-bytes")
    key = f"blobs/{'a' * 2}/{'a' * 64}/serial.log"
    assert storage.exists(key) is False
    url = storage.upload_file(src, key, content_type="text/plain")
    assert url == f"https://qa-evidence.horneroos.com/{key}"
    dest = tmp_path / "out.log"
    storage.fetch_file(url, dest)
    assert dest.read_bytes() == b"fetched-log-bytes"

    assert [c[0] for c in calls] == ["HEAD", "PUT", "GET"]
    put_headers = {k.lower(): v for k, v in calls[1][2].items()}
    assert put_headers["authorization"].startswith("AWS4-HMAC-SHA256 Credential=AKIAEXAMPLE/")
    assert put_headers["x-amz-content-sha256"] == sha256_file(src)


def test_cli_evidence_digests_offload_and_verify(
    tmp_path: Path, save_png: SavePng, capsys: pytest.CaptureFixture[str]
) -> None:
    b = Bundle.create(tmp_path / "runs", "r-cli", {"scenario": "smoke/x"}, "id: smoke/x\n")
    b.screenshot(save_png(desktop(), "shot.png"), "desktop")
    (b.root / "logs" / "guest.log").write_text("ok\n", encoding="utf-8")
    b.finish({"verdict": "pass", "class": None})

    assert main(["evidence", "digests", str(b.root)]) == 0
    assert (b.root / "artifact_digests.json").is_file()

    mirror_dir = tmp_path / "mirror"
    assert (
        main(
            [
                "evidence",
                "offload",
                str(b.root),
                "--mirror-dir",
                str(mirror_dir),
                "--prune-local",
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert not (b.root / "logs" / "guest.log").exists()
    assert main(["evidence", "verify", str(b.root), "--mirror-dir", str(mirror_dir)]) == 0
    assert "verified 2 artifact(s)" in capsys.readouterr().out


def test_gaming_and_studio_gates_accept_offloaded_artifact_digests_bundle(tmp_path: Path) -> None:
    scenario = (
        "id: gaming/clean-install\npurpose: Test offloaded gate bundle.\n"
        "instruction: Inspect.\nproof:\n"
        "  - note: Probe\n"
        '    probe: {run: "true", equals: ""}\n'
    )
    fixture_path = tmp_path / "fixtures" / "vm.yaml"
    fixture_path.parent.mkdir(parents=True)
    fixture_body = (
        "schema: hornero.qa.studio-fixture/1\n"
        "id: qemu-gaming-v1\n"
        "kind: virtual\n"
        "hardware: {gpu: virtual}\n"
        "software: {kernel: pinned}\n"
    )
    fixture_path.write_text(fixture_body, encoding="utf-8")
    fixture_sha = hashlib.sha256(fixture_body.encode()).hexdigest()

    pins = {
        "shell_sha": "a" * 40,
        "config_sha": "b" * 40,
        "horneroctl_sha256": "c" * 64,
        "image_sha256": "3" * 64,
        "guest_sha": "d" * 40,
        "iso_sha256": "e" * 64,
        "manifest_sha256": "f" * 64,
        "catalogue_sha256": "1" * 64,
        "hardware_fixture": "qemu-gaming-v1",
        "hardware_fixture_sha256": fixture_sha,
    }
    runs_dir = tmp_path / "runs"
    bundle = runs_dir / "run-offloaded"
    (bundle / "screenshots").mkdir(parents=True)
    (bundle / "logs").mkdir()
    out = io.BytesIO()
    Image.new("RGB", (2, 2)).save(out, format="PNG")
    (bundle / "screenshots" / "001-final.png").write_bytes(out.getvalue())
    (bundle / "logs" / "serial.log").write_text("booted", encoding="utf-8")
    (bundle / "scenario.yaml").write_text(scenario, encoding="utf-8")
    (bundle / "actions.jsonl").write_text('{"t":0.1,"kind":"ready"}\n', encoding="utf-8")
    (bundle / "assertions.json").write_text(
        '[{"kind":"probe","where":"proof 0","ok":true,"detail":"ok"}]\n', encoding="utf-8"
    )
    (bundle / "run.json").write_text(
        json.dumps(
            {
                "schema": "hornero.qa.run/1",
                "run_id": "run-offloaded",
                "scenario": "gaming/clean-install",
                "started": "2026-11-26T00:00:00Z",
                "image_sha256": pins["image_sha256"],
                "product": pins,
                "environment": {},
                "catalogues": {},
            }
        ),
        encoding="utf-8",
    )
    (bundle / "result.json").write_text(
        json.dumps({"run_id": "run-offloaded", "verdict": "pass", "finished": "2026-11-26T00:01:00Z"}),
        encoding="utf-8",
    )
    mirror = LocalMirrorStorage(tmp_path / "mirror")
    offload_bundle(bundle, mirror, prune_local=True)

    # Studio gate accepts single-item manifest backed by artifact_digests.json.
    studio_manifest = tmp_path / "studio.yaml"
    studio_manifest.write_text(
        yaml.safe_dump(
            {
                "schema": "hornero.qa.studio-acceptance/1",
                "edition_state": "planned",
                "items": [
                    {
                        "id": "clean-install-first-boot",
                        "outcome": "Clean install",
                        "required": True,
                        "condition": "always",
                        "enabled": None,
                        "owner_issues": ["qa#39"],
                        "evidence_kind": "bundle",
                        "fixture": {
                            "id": "qemu-gaming-v1",
                            "approved": True,
                            "sha256": fixture_sha,
                            "manifest": "fixtures/vm.yaml",
                            "notes": "Virtual fixture",
                        },
                        "status": "accepted",
                        "evidence": [
                            {
                                "kind": "bundle",
                                "run_id": "run-offloaded",
                                "scenario": "gaming/clean-install",
                                "scenario_sha256": hashlib.sha256(scenario.encode()).hexdigest(),
                                "bundle_sha256": bundle_digest(bundle),
                                "pins": pins,
                            }
                        ],
                        "review": {
                            "decision": "accepted",
                            "reference": "https://github.com/HorneroOS/qa/pull/99",
                        },
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    studio_report = evaluate_studio_gate(studio_manifest, runs_dir)
    assert studio_report["eligible_for_owner_review"] is True

    # Gaming gate resolves the offloaded bundle entry identically without local PNGs/logs.
    gaming_doc = yaml.safe_load((Path(__file__).parents[1] / "docs" / "gaming-acceptance.yaml").read_text())
    for item in gaming_doc["items"]:
        if item["id"] == "clean-install-first-boot":
            item["fixture"] = {
                "id": "qemu-gaming-v1",
                "approved": True,
                "sha256": fixture_sha,
                "manifest": "fixtures/vm.yaml",
                "notes": "Virtual fixture",
            }
            item["evidence"] = [
                {
                    "kind": "bundle",
                    "run_id": "run-offloaded",
                    "scenario": "gaming/clean-install",
                    "scenario_sha256": hashlib.sha256(scenario.encode()).hexdigest(),
                    "bundle_sha256": bundle_digest(bundle),
                    "pins": pins,
                }
            ]
            item["review"] = {
                "decision": "accepted",
                "reference": "https://github.com/HorneroOS/qa/pull/99",
            }
    gaming_manifest = tmp_path / "gaming.yaml"
    gaming_manifest.write_text(yaml.safe_dump(gaming_doc), encoding="utf-8")
    gaming_report = evaluate_gaming_gate(gaming_manifest, runs_dir)
    clean_item = next(i for i in gaming_report["items"] if i["id"] == "clean-install-first-boot")
    assert clean_item["blocking_reasons"] == []
    assert build_artifact_digests(bundle)["artifacts"] == {}
