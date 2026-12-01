"""Offscreen visual evidence: reproducible PNG captures, honestly labelled.

Reuses the shell checkout's own offscreen render harness
(``tests/render/build.sh`` / ``build-dash.sh`` / ``render.sh`` and
``tests/qml/popouts/harness.qml``) read-only; it duplicates no QML scenes.
Every capture is labelled ``environment=offscreen/no-hardware``: Qt
offscreen has no GPU, compositor frame clock or 120 Hz output, so no
frame-time, GPU or hardware claim is ever made from these images. A scene
that cannot render offscreen is recorded ``inconclusive`` with the exact
log tail, never filled in with a mockup.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from PIL import Image

SCHEMA = "hornero.qa.visual-evidence/1"
ENVIRONMENT = "offscreen/no-hardware"
LIMITATIONS = [
    "offscreen only: no real GPU, compositor frame clock, refresh rate, frame-time or 120 Hz claim",
    "intermediate frames are grabToImage stills from the shell harness, not compositor frames",
    "wallpaper gallery PanelWindow scene may not render offscreen; failure is recorded, not mocked",
]

WARNING_RE = re.compile(r"\b(WARN|Warning|QML.*Error|TypeError|ReferenceError)\b")


def _run(cmd: list[str], env: dict[str, str], timeout: int = 180) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env, check=False)


def _png_info(path: Path) -> dict[str, Any]:
    if not path.exists() or path.stat().st_size == 0:
        return {"exists": False}
    with Image.open(path) as img:
        gray = img.convert("L")
        pixels = list(gray.getdata())
        mean = round(sum(pixels) / max(1, len(pixels)), 3)
        size = img.size
    data = path.read_bytes()
    return {
        "exists": True,
        "bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "width": size[0],
        "height": size[1],
        "mean_luminance": mean,
        "blank": mean < 2.0 or mean > 253.0,
    }


def _warnings(log: str) -> list[str]:
    return [
        ln.strip()[-300:].replace(str(Path.home()), "~") for ln in log.splitlines() if WARNING_RE.search(ln)
    ][:20]


def _scene(scene_id: str, status: str, png: Path | None, command: str, log: str) -> dict[str, Any]:
    info = _png_info(png) if png else {"exists": False}
    if status == "pass" and (not info.get("exists") or info.get("blank")):
        status = "inconclusive"
    return {
        "id": scene_id,
        "status": status,
        "environment": ENVIRONMENT,
        "command": command,
        "png": png.name if png else None,
        "image": info,
        "warnings": _warnings(log),
        "warning_count": len(_warnings(log)),
        "log_tail": log[-1500:].replace(str(Path.home()), "~"),
    }


def _render(
    shell: Path, tree: Path, preset: Path, out: Path, extra_env: dict[str, str], scratch: Path
) -> tuple[str, str]:
    env = dict(os.environ, HORNERO_SCRATCH=str(scratch), **extra_env)
    cmd = [
        "bash",
        str(shell / "tests/render/render.sh"),
        str(tree),
        str(preset),
        "-",
        "-",
        "1280",
        "800",
        "1",
        str(out),
    ]
    proc = _run(cmd, env)
    log_path = Path(f"{out}.log")
    log = log_path.read_text(errors="replace") if log_path.exists() else proc.stdout + proc.stderr
    status = "pass" if _png_info(out).get("exists") else "inconclusive"
    return status, log + proc.stdout


def run_visual_evidence(shell: Path, out_dir: Path) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    scenes: list[dict[str, Any]] = []
    render_dir = shell / "tests/render"
    missing = [t for t in ("qs", "dbus-run-session", "rsync") if not shutil.which(t)]
    if missing or not render_dir.exists():
        reason = f"missing tools {missing} or shell render harness {render_dir}"
        for sid in (
            "workspace-plate",
            "workspace-morph",
            "dashboard-dark",
            "dashboard-light",
            "network-radar",
            "wallpaper-gallery",
        ):
            scenes.append({**_scene(sid, "inconclusive", None, "", reason), "log_tail": reason})
        report = {
            "schema": SCHEMA,
            "environment": ENVIRONMENT,
            "limitations": LIMITATIONS,
            "shell": shell.name,
            "scenes": scenes,
            "verdict": "inconclusive",
        }
        (out_dir / "visual-evidence.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        return report

    scratch = out_dir / "scratch"
    work = out_dir / "work"
    work.mkdir(parents=True, exist_ok=True)
    base_env = dict(os.environ, HORNERO_SCRATCH=str(scratch), TMPDIR=str(out_dir))
    # Workspace / panel tree (shell harness, read-only source).
    ws_tree = work / "ws-tree"
    _run(["bash", str(render_dir / "build.sh"), str(shell), str(ws_tree)], base_env)
    cockpit = shell / "presets/cockpit.json"
    # Plate at rest.
    out = out_dir / "workspace-plate.png"
    status, log = _render(shell, ws_tree, cockpit, out, {"WSACTIVE": "1"}, scratch)
    scenes.append(
        _scene(
            "workspace-plate",
            status,
            out,
            f"bash tests/render/render.sh <ws-tree> presets/cockpit.json - - 1280 800 1 {out.name}"
            "  # WSACTIVE=1 QT_QPA_PLATFORM=offscreen (via render.sh)",
            log,
        )
    )
    # Light panel.
    light_preset = work / "light.json"
    light_preset.write_text(json.dumps({"appearance": {"theme": "hornero-signal-day"}}), encoding="utf-8")
    out = out_dir / "panel-light.png"
    status, log = _render(shell, ws_tree, light_preset, out, {"WSACTIVE": "1"}, scratch)
    scenes.append(
        _scene(
            "panel-light",
            status,
            out,
            f"bash tests/render/render.sh <ws-tree> <light> - - 1280 800 1 {out.name}"
            "  # preset theme=hornero-signal-day",
            log,
        )
    )
    # Morph face vs Plate: face=morph (shell #782) with travel frames, scale x10.
    morph_preset = work / "morph.json"
    morph_preset.write_text(
        json.dumps(
            {"bar": {"workspaces": {"face": "morph"}}, "appearance": {"anim": {"durations": {"scale": 10}}}}
        ),
        encoding="utf-8",
    )
    frames_dir = out_dir / "workspace-morph-frames"
    frames_dir.mkdir(exist_ok=True)
    out = out_dir / "workspace-morph.png"
    status, log = _render(
        shell,
        ws_tree,
        morph_preset,
        out,
        {"WSACTIVE": "1", "WSTO": "4", "HFRAMES": str(frames_dir), "HFRAMEMS": "200", "HFRAMECOUNT": "6"},
        scratch,
    )
    morph = _scene(
        "workspace-morph",
        status,
        out,
        f"WSACTIVE=1 WSTO=4 HFRAMES={frames_dir.name} HFRAMEMS=200 HFRAMECOUNT=6 "
        f"bash tests/render/render.sh <ws-tree> <morph scale=10> - - 1280 800 1 {out.name}",
        log,
    )
    morph["frames"] = [_png_info(p) | {"file": p.name} for p in sorted(frames_dir.glob("*.png"))]
    scenes.append(morph)
    # Dashboard Light/Dark via dash harness.
    dash_tree = work / "dash-tree"
    _run(["bash", str(render_dir / "build-dash.sh"), str(shell), str(dash_tree)], base_env)
    for sid, theme in (("dashboard-dark", "hornero-signal-night"), ("dashboard-light", "hornero-signal-day")):
        preset = work / f"{sid}.json"
        preset.write_text(json.dumps({"appearance": {"theme": theme}}), encoding="utf-8")
        out = out_dir / f"{sid}.png"
        status, log = _render(shell, dash_tree, preset, out, {}, scratch)
        scenes.append(
            _scene(
                sid,
                status,
                out,
                f"bash tests/render/render.sh <dash-tree> <preset theme={theme}> - - 1280 800 1 {out.name}",
                log,
            )
        )
    # Network RadarOrbit via shell popouts harness (real Wrapper/Network page).
    scenes.append(_network_radar(shell, out_dir, work))
    # Wallpaper gallery: no offscreen harness exists in shell; attempt is not
    # fabricated — record the limitation with the harness inventory as proof.
    scenes.append(
        _scene(
            "wallpaper-gallery",
            "inconclusive",
            None,
            "no shell offscreen wallpaper-gallery harness "
            "(tests/render has harness.qml/dash-harness.qml only)",
            "LIMIT: WallpaperGalleryWindow is a PanelWindow scene with no "
            "offscreen harness in shell tests/render or tests/qml; not rendered "
            "offscreen. Guest lane: hornero-qa run perf/motion-wallpaper-reveal",
        )
    )
    verdict = (
        "pass"
        if all(s["status"] == "pass" for s in scenes if s["id"] != "wallpaper-gallery")
        else "inconclusive"
    )
    report = {
        "schema": SCHEMA,
        "environment": ENVIRONMENT,
        "limitations": LIMITATIONS,
        "shell": shell.name,
        "scenes": scenes,
        "verdict": verdict,
    }
    (out_dir / "visual-evidence.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


def _network_radar(shell: Path, out_dir: Path, work: Path) -> dict[str, Any]:
    tmp = work / "popout-network"
    tmp.mkdir(parents=True, exist_ok=True)
    root = tmp / "root"

    def ignore(_d: str, names: list[str]) -> list[str]:
        return [n for n in names if n in {".git", "tests", "docs", "build", "__pycache__", "assets"}]

    try:
        shutil.copytree(shell, root, ignore=ignore, symlinks=True, ignore_dangling_symlinks=True)
        if (shell / "assets").exists():
            os.symlink(shell / "assets", root / "assets")
        # Inline copy of shell's _strip_panel_windows (tests are excluded from the copy).
        import re as _re

        for name in ("Notifs.qml", "IdleInhibitor.qml", "Experience.qml"):
            p = root / "services" / name
            t = p.read_text(encoding="utf-8")
            t = _re.sub(r"window: PanelWindow \{.*?\n        \}\n", "window: null\n", t, flags=_re.S)
            t = t.replace("PanelWindow {", "Item {")
            t = _re.sub(r'\n\s*color: "transparent"\n', "\n", t)
            t = _re.sub(r"\n\s*mask: Region \{\}\n", "\n", t)
            p.write_text(t, encoding="utf-8")
        shutil.copy(shell / "tests/qml/popouts/harness.qml", root / "shell.qml")
        xdg = tmp / "xdg"
        for sub in ("config/hornero", "state/hornero", "data/hornero", "cache", "home", "rt"):
            (xdg / sub).mkdir(parents=True, exist_ok=True)
        (xdg / "rt").chmod(0o700)
        (xdg / "config/hornero/shell.json").write_text(
            (shell / "config/shell.default.json").read_text(encoding="utf-8"), encoding="utf-8"
        )
        out = out_dir / "network-radar.png"
        env = {
            "PATH": os.environ.get("PATH", ""),
            "XDG_CONFIG_HOME": str(xdg / "config"),
            "XDG_STATE_HOME": str(xdg / "state"),
            "XDG_DATA_HOME": str(xdg / "data"),
            "XDG_CACHE_HOME": str(xdg / "cache"),
            "XDG_RUNTIME_DIR": str(xdg / "rt"),
            "HOME": str(xdg / "home"),
            "QML2_IMPORT_PATH": os.pathsep.join(
                filter(None, [str(root / "plugin/qml"), os.environ.get("HORNERO_PLUGIN_QML", "")])
            ),
            "QT_QPA_PLATFORM": "offscreen",
            "LIBGL_ALWAYS_SOFTWARE": "1",
            "PO_EDGE": "top",
            "PO_STYLE": "attached",
            "PO_NAME": "network",
            "PO_W": "1280",
            "PO_H": "800",
            "PO_OUT": str(out),
        }
        proc = _run(
            ["dbus-run-session", "--", shutil.which("qs") or "qs", "-p", str(root), "--no-duplicate"],
            env,
            timeout=120,
        )
        log = re.sub(r"\x1b\[[0-9;]*m", "", proc.stdout + proc.stderr)
        status = "pass" if _png_info(out).get("exists") and "POPO " in log else "inconclusive"
        scene = _scene(
            "network-radar",
            status,
            out,
            "PO_NAME=network PO_EDGE=top QT_QPA_PLATFORM=offscreen "
            "dbus-run-session -- qs -p <popout-tree> --no-duplicate "
            "# shell tests/qml/popouts/harness.qml",
            log,
        )
        scene["popo_report_present"] = "POPO " in log
        return scene
    except Exception as exc:  # recorded honestly, never mocked
        return _scene(
            "network-radar", "inconclusive", None, "popout harness copy/run", f"{type(exc).__name__}: {exc}"
        )
