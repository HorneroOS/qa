"""Tests for the Shell 2.0.0 6-composition showcase capture pipeline."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from PIL import Image

from hornero_qa.cli import build_parser
from hornero_qa.showcase import (
    COMPOSITION_MAP,
    SCHEMA,
    SHOWCASE_COMPOSITIONS,
    ShowcaseError,
    build_shell_config,
    encode_clip_pair,
    prepare_isolated_xdg,
    resolve_theme_scheme,
    run_showcase,
    verify_showcase_video,
)


def _write_fake_shell_and_config(base: Path) -> tuple[Path, Path]:
    shell = base / "shell"
    config = base / "config"
    (shell / "config").mkdir(parents=True)
    (shell / "presets").mkdir(parents=True)
    (shell / "assets").mkdir(parents=True)
    (shell / "shell.qml").write_text("// stub\n", encoding="utf-8")
    (shell / "config" / "shell.default.json").write_text(
        json.dumps(
            {
                "appearance": {
                    "personality": "cozy",
                    "theme": "hornero-signal-night",
                    "motionProfile": "balanced",
                    "cozyChips": True,
                    "atmosphere": {"enabled": True, "mascot": True},
                },
                "bar": {
                    "persistent": True,
                    "workspaces": {"face": "plate", "activeIndicator": True, "showUnoccupied": True},
                    "bars": [],
                },
                "background": {"enabled": True, "wallpaperEnabled": True, "desktopClock": {"enabled": True}},
            }
        ),
        encoding="utf-8",
    )
    for preset in ("hornero-left", "dock-bottom", "cockpit", "cockpit-clear"):
        (shell / "presets" / f"{preset}.json").write_text(
            json.dumps({"_name": preset, "bar": {"persistent": True, "bars": []}}),
            encoding="utf-8",
        )

    (config / "profiles" / "themes" / "jacaranda").mkdir(parents=True)
    (config / "profiles" / "themes" / "jacaranda" / "theme.json").write_text(
        json.dumps(
            {
                "schemaVersion": 2,
                "id": "jacaranda",
                "mode": "light",
                "palette": {
                    "ground": "#EAE7F3",
                    "base": "#F3F0F9",
                    "panel": "#F8F6FC",
                    "ink": "#2B2640",
                    "signal": "#6538A6",
                },
                "terminal": ["#2B2640"],
            }
        ),
        encoding="utf-8",
    )
    wall = config / "assets" / "wallpapers" / "hornero-signal-night"
    wall.mkdir(parents=True)
    Image.new("RGB", (64, 36), color=(24, 30, 42)).save(wall / "signal-grid-night.png")
    return shell, config


def test_six_required_compositions_defined() -> None:
    ids = [c.id for c in SHOWCASE_COMPOSITIONS]
    assert ids == [
        "cozy-desktop",
        "kawaii-desktop",
        "signal-night",
        "professional-light",
        "studio",
        "gaming",
    ]
    assert COMPOSITION_MAP["cozy-desktop"].personality == "cozy"
    assert COMPOSITION_MAP["cozy-desktop"].workspace_face == "cozy"
    assert COMPOSITION_MAP["cozy-desktop"].companion_visible is True
    assert COMPOSITION_MAP["kawaii-desktop"].personality == "kawaii"
    assert COMPOSITION_MAP["kawaii-desktop"].theme == "jacaranda"
    assert COMPOSITION_MAP["signal-night"].workspace_face == "plate"
    assert COMPOSITION_MAP["professional-light"].personality == "quiet"
    assert COMPOSITION_MAP["professional-light"].theme == "hornero-signal-alabaster"
    assert COMPOSITION_MAP["studio"].experience == "studio"
    assert COMPOSITION_MAP["studio"].workspace_face == "trace"
    assert COMPOSITION_MAP["gaming"].personality == "arcade"
    assert COMPOSITION_MAP["gaming"].experience == "gaming"
    assert COMPOSITION_MAP["gaming"].workspace_face == "pixel"
    assert COMPOSITION_MAP["gaming"].wallpaper == "buenos-aires-nocturno/buenos-aires-skyline-night.jpg"


def test_compositions_align_with_config_nests_when_present() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    nests_dir = repo_root.parent / "config" / "profiles" / "nests"
    if not nests_dir.is_dir():
        pytest.skip("sibling HorneroOS/config checkout not present")
    for comp in SHOWCASE_COMPOSITIONS:
        nest_path = nests_dir / f"{comp.id}.json"
        assert nest_path.is_file(), f"missing nest preset {nest_path}"
        nest: dict[str, Any] = json.loads(nest_path.read_text(encoding="utf-8"))
        assert nest["id"] == comp.id
        assert nest["personality"] == comp.personality
        assert nest["theme"] == comp.theme
        assert nest["layoutPreset"] == comp.layout_preset
        assert nest["experienceMode"] == comp.experience
        assert nest["workspaceFace"] == comp.workspace_face
        assert nest["wallpaper"] == comp.wallpaper


def test_isolated_xdg_and_external_theme_scheme(tmp_path: Path) -> None:
    shell, config = _write_fake_shell_and_config(tmp_path)
    runtime_dir = tmp_path / "rt"
    runtime_dir.mkdir()
    kawaii = COMPOSITION_MAP["kawaii-desktop"]
    env = prepare_isolated_xdg(kawaii, tmp_path / "work", shell, config, None, runtime_dir)

    assert env["XDG_RUNTIME_DIR"] == str(runtime_dir)
    assert env["HOME"].startswith(str(tmp_path))
    assert not env["XDG_CONFIG_HOME"].startswith(str(Path.home() / ".config"))

    shell_json = json.loads((Path(env["XDG_CONFIG_HOME"]) / "hornero" / "shell.json").read_text())
    assert shell_json["appearance"]["personality"] == "kawaii"
    assert shell_json["appearance"]["theme"] == "jacaranda"
    assert shell_json["bar"]["workspaces"]["face"] == "morph"

    exp_json = json.loads((Path(env["XDG_STATE_HOME"]) / "hornero" / "experience.json").read_text())
    assert exp_json["mode"] == "everyday"

    scheme_json = json.loads((Path(env["XDG_STATE_HOME"]) / "hornero" / "signal" / "scheme.json").read_text())
    assert scheme_json["id"] == "jacaranda"
    assert scheme_json["mode"] == "light"
    assert resolve_theme_scheme("missing-theme", config) is None

    data_home = Path(env["XDG_DATA_HOME"])
    assert env["XDG_DATA_DIRS"].startswith(str(data_home))
    hicolor = data_home / "icons" / "hicolor"
    assert (hicolor / "index.theme").is_file()
    for icon_name in (
        "org.xfce.thunar",
        "thunar",
        "witty",
        "com.witty_terminal.witty",
        "kitty",
        "firefox",
        "application-x-executable",
    ):
        svg_path = hicolor / "scalable" / "apps" / f"{icon_name}.svg"
        assert svg_path.is_file()
        assert "<svg " in svg_path.read_text(encoding="utf-8")
    assert (data_home / "pixmaps" / "org.xfce.thunar.svg").is_file()
    assert (data_home / "pixmaps" / "application-x-executable.svg").is_file()


def test_build_shell_config_rejects_missing_preset(tmp_path: Path) -> None:
    shell, _ = _write_fake_shell_and_config(tmp_path)
    (shell / "presets" / "cockpit.json").unlink()
    with pytest.raises(ShowcaseError, match="missing layout preset"):
        build_shell_config(COMPOSITION_MAP["signal-night"], shell, None)


def test_encode_and_verify_showcase_video_zero_blank_frames(tmp_path: Path) -> None:
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg not available on PATH")

    frames_dir = tmp_path / "frames"
    frames_dir.mkdir()
    width, height = 320, 180
    for i in range(16):
        t = i / 15.0
        arr = np.zeros((height, width, 3), dtype=np.uint8)
        arr[..., 0] = int(30 + 160 * t)
        arr[..., 1] = int(40 + 80 * t)
        arr[..., 2] = int(60 + 40 * t)
        Image.fromarray(arr, mode="RGB").save(frames_dir / f"frame-{i:04d}.png")

    mp4_out = tmp_path / "clip.mp4"
    webm_out = tmp_path / "clip.webm"
    encode_clip_pair(frames_dir / "frame-%04d.png", mp4_out, webm_out, fps=15)
    assert mp4_out.is_file() and mp4_out.stat().st_size > 0
    assert webm_out.is_file() and webm_out.stat().st_size > 0

    mp4_check = verify_showcase_video(mp4_out, fps=15.0)
    webm_check = verify_showcase_video(webm_out, fps=15.0)
    assert mp4_check["blank_mid_transition_count"] == 0
    assert webm_check["blank_mid_transition_count"] == 0
    assert mp4_check["flicker_count"] == 0
    assert webm_check["flicker_count"] == 0

    # Injecting a mid-transition black frame must fail verification.
    Image.new("RGB", (width, height), color=(0, 0, 0)).save(frames_dir / "frame-0008.png")
    bad_mp4 = tmp_path / "bad.mp4"
    bad_webm = tmp_path / "bad.webm"
    encode_clip_pair(frames_dir / "frame-%04d.png", bad_mp4, bad_webm, fps=15)
    with pytest.raises(ShowcaseError, match="zero-blank-frame check"):
        verify_showcase_video(bad_mp4, fps=15.0)


def test_cli_and_error_guards(tmp_path: Path) -> None:
    parser = build_parser()
    args = parser.parse_args(
        [
            "showcase",
            "run",
            "--shell",
            str(tmp_path),
            "--out",
            str(tmp_path / "out"),
            "--backend",
            "offscreen",
            "--composition",
            "cozy-desktop",
        ]
    )
    assert args.cmd == "showcase"
    assert args.showcase_cmd == "run"
    assert args.backend == "offscreen"
    assert args.composition == ["cozy-desktop"]
    assert SCHEMA == "hornero.qa.showcase/1"

    with pytest.raises(ShowcaseError, match="shell checkout not found"):
        run_showcase(tmp_path / "missing", tmp_path / "out")

    shell, _ = _write_fake_shell_and_config(tmp_path)
    with pytest.raises(ShowcaseError, match="unknown showcase composition"):
        run_showcase(shell, tmp_path / "out", composition_ids=["nope"])

    only_args = parser.parse_args(
        [
            "showcase",
            "run",
            "--shell",
            str(tmp_path),
            "--out",
            str(tmp_path / "out"),
            "--backend",
            "offscreen",
            "--only",
            "kawaii-desktop,gaming",
        ]
    )
    assert only_args.only == ["kawaii-desktop,gaming"]


def test_preserve_existing_updates_only_selected_manifest_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shell, config = _write_fake_shell_and_config(tmp_path)
    out_dir = tmp_path / "out"
    out_dir.mkdir(parents=True)
    preserved_cozy = {"id": "cozy-desktop", "png": {"sha256": "keep-cozy"}}
    stale_gaming = {"id": "gaming", "png": {"sha256": "old-gaming"}}
    preserved_studio = {"id": "studio", "png": {"sha256": "keep-studio"}}
    (out_dir / "manifest.json").write_text(
        json.dumps(
            {
                "schema": SCHEMA,
                "compositions": [preserved_cozy, preserved_studio, stale_gaming],
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr("hornero_qa.showcase._build_offscreen_shell_tree", lambda _s, _d: None)
    monkeypatch.setattr(
        "hornero_qa.showcase._capture_offscreen_composition",
        lambda comp, *_args: {"id": comp.id, "png": {"sha256": f"new-{comp.id}"}},
    )

    manifest = run_showcase(
        shell,
        out_dir,
        config_dir=config,
        backend="offscreen",
        composition_ids=["gaming", "kawaii-desktop"],
        preserve_existing=True,
    )
    ids = [entry["id"] for entry in manifest["compositions"]]
    assert ids == ["cozy-desktop", "kawaii-desktop", "studio", "gaming"]
    by_id = {entry["id"]: entry for entry in manifest["compositions"]}
    assert by_id["cozy-desktop"]["png"]["sha256"] == "keep-cozy"
    assert by_id["studio"]["png"]["sha256"] == "keep-studio"
    assert by_id["kawaii-desktop"]["png"]["sha256"] == "new-kawaii-desktop"
    assert by_id["gaming"]["png"]["sha256"] == "new-gaming"
