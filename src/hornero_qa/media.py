"""Promote certified screenshots to product media (website build input).

Only frames from PASS runs, and only the names a scenario lists under
`media`, are exported. Every file keeps its provenance sidecar and is
re-hashed on export, so a consumer can verify what it publishes.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
from pathlib import Path
from typing import Any

import yaml

from hornero_qa.evidence import load_bundle
from hornero_qa.vision import frame_sha256

MANIFEST_SCHEMA = "hornero.qa.media/1"
_SEQ = re.compile(r"^\d{3}-")
_VIDEO_EXTS = {".mkv", ".mp4", ".webm"}


class MediaError(ValueError):
    pass


def _load_sidecar(media: Path) -> dict[str, Any]:
    """Load a media file's provenance sidecar; every export requires one."""
    sidecar_path = media.with_suffix(".json")
    if not sidecar_path.is_file():
        raise MediaError(f"{media}: missing provenance sidecar {sidecar_path.name}")
    try:
        data: dict[str, Any] = json.loads(sidecar_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise MediaError(f"{sidecar_path}: corrupt sidecar JSON ({exc.msg})") from exc
    return data


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def export(bundles: list[Path], out: Path) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    recordings: list[dict[str, Any]] = []
    seen: dict[str, str] = {}
    seen_recordings: dict[str, str] = {}
    for root in bundles:
        b = load_bundle(root)
        run, res = b["run"] or {}, b["result"] or {}
        if res.get("verdict") != "pass":
            raise MediaError(f"{root}: verdict {res.get('verdict')!r}; only passing runs are promoted")
        scenario = yaml.safe_load((root / "scenario.yaml").read_text(encoding="utf-8")) or {}
        wanted = set(scenario.get("media", []))
        for shot in b["screenshots"]:
            name = _SEQ.sub("", Path(shot).stem)
            if name not in wanted:
                continue
            src = root / "screenshots" / shot
            sidecar = _load_sidecar(src)
            digest = frame_sha256(src)
            if digest != sidecar.get("sha256"):
                raise MediaError(f"{src}: sha256 does not match its sidecar")
            dest = out / run["scenario"] / f"{name}.png"
            rel = dest.relative_to(out).as_posix()
            if rel in seen:
                raise MediaError(
                    f"{rel}: exported twice ({seen[rel]}, {run['run_id']}); pass one run per scenario"
                )
            seen[rel] = run["run_id"]
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dest)
            shutil.copyfile(src.with_suffix(".json"), dest.with_suffix(".json"))
            items.append(
                {
                    "file": rel,
                    "sha256": digest,
                    "scenario": run["scenario"],
                    "run_id": run["run_id"],
                    "product": run.get("product", {}),
                }
            )
        rec_cfg = scenario.get("record") or {}
        if isinstance(rec_cfg, dict) and rec_cfg.get("enabled"):
            for rec_name in b.get("recordings", []):
                rec_src = root / "recordings" / rec_name
                if not rec_src.is_file() or rec_src.suffix not in _VIDEO_EXTS:
                    continue
                rec_sidecar_path = rec_src.with_suffix(".json")
                rec_digest = _file_sha256(rec_src)
                rec_sidecar = _load_sidecar(rec_src)
                if rec_digest != rec_sidecar.get("sha256"):
                    raise MediaError(f"{rec_src}: sha256 does not match its sidecar")
                rec_dest = out / run["scenario"] / rec_src.name
                rec_rel = rec_dest.relative_to(out).as_posix()
                if rec_rel in seen_recordings:
                    raise MediaError(
                        f"{rec_rel}: exported twice ({seen_recordings[rec_rel]}, {run['run_id']}); "
                        "pass one run per scenario"
                    )
                seen_recordings[rec_rel] = run["run_id"]
                rec_dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(rec_src, rec_dest)
                shutil.copyfile(rec_sidecar_path, rec_dest.with_suffix(".json"))
                recordings.append(
                    {
                        "file": rec_rel,
                        "sha256": rec_digest,
                        "scenario": run["scenario"],
                        "run_id": run["run_id"],
                        "profile": rec_cfg.get("profile"),
                        "fps": rec_cfg.get("fps"),
                        "product": run.get("product", {}),
                    }
                )
    manifest: dict[str, Any] = {"schema": MANIFEST_SCHEMA, "items": sorted(items, key=lambda i: i["file"])}
    if recordings:
        manifest["recordings"] = sorted(recordings, key=lambda r: r["file"])
    out.mkdir(parents=True, exist_ok=True)
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest
