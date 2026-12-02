"""Shell 2.0.0 showcase capture pipeline: 6 compositions -> PNG, MP4, WebM, manifest.json.

Prefers an isolated headless Wayland session (``Hyprland`` + ``quickshell`` +
``grim`` / ``wf-recorder``) when the host can open an isolated Aquamarine
backend without touching the operator's live desktop. When headless Hyprland
cannot start (for example in a remote SSH/CI environment lacking a VT seat or
GBM allocator), falls back transparently to ``offscreen-quickshell``: launching
an isolated ``qs`` process against a read-only staged copy of ``HorneroOS/shell``
plus ``HorneroOS/config`` and ``HorneroOS/plugins`` with
``QT_QPA_PLATFORM=offscreen``, capturing ordered ``1920x1080`` ``grabToImage``
frames during live workspace/widget transitions, encoding ``.mp4`` (H.264) and
``.webm`` (VP9) via ``ffmpeg``, and verifying zero blank mid-transition frames
with :func:`hornero_qa.perf_motion.analyze_video`.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from PIL import Image

from hornero_qa.perf_motion import PerfMotionError, analyze_video

SCHEMA = "hornero.qa.showcase/1"
DEFAULT_WIDTH = 1920
DEFAULT_HEIGHT = 1080
DEFAULT_FPS = 15
DEFAULT_DURATION_S = 2.0

OFFSCREEN_LIMITATIONS = [
    (
        "offscreen-quickshell fallback: rendered via Qt offscreen QPA + grabToImage "
        "(no hardware DRM/KMS scanout)"
    ),
    "video clips encoded from deterministic 1920x1080 shell frame sequences via ffmpeg",
]

HYPRLAND_LIMITATIONS = [
    "headless Hyprland virtual output (AQ_BACKENDS=headless); no physical panel refresh rate claim",
]


class ShowcaseError(RuntimeError):
    """Explicit failure in showcase preparation, capture, encoding, or verification."""


@dataclass(frozen=True)
class ShowcaseComposition:
    id: str
    name: str
    personality: str
    theme: str
    layout_preset: str
    experience: str
    workspace_face: str
    wallpaper: str
    surface: str
    companion_visible: bool
    companion_line: str
    description: str
    recommended_extensions: tuple[str, ...]
    ws_from: int = 1
    ws_to: int = 4


SHOWCASE_COMPOSITIONS: tuple[ShowcaseComposition, ...] = (
    ShowcaseComposition(
        id="cozy-desktop",
        name="Cozy Desktop",
        personality="cozy",
        theme="hornero-signal-night",
        layout_preset="hornero-left",
        experience="everyday",
        workspace_face="morph",
        wallpaper="hornero-signal-night/signal-grid-night.png",
        surface="desktop",
        companion_visible=True,
        companion_line="Cozy + Signal ready — workspace morph active.",
        description=(
            "Warm ceramic/graphite balance with Cozy personality, Hornero Left rail, "
            "Morph workspace face, and Javi companion."
        ),
        recommended_extensions=("hornero-calendar", "hornero-weather", "hornero-quick-notes"),
        ws_from=1,
        ws_to=4,
    ),
    ShowcaseComposition(
        id="kawaii-desktop",
        name="Kawaii Desktop",
        personality="kawaii",
        theme="jacaranda",
        layout_preset="dock-bottom",
        experience="everyday",
        workspace_face="morph",
        wallpaper="catppuccin-latte/cherry-blossom-blue-sky.jpg",
        surface="desktop",
        companion_visible=True,
        companion_line="Jacaranda bloom — warm chips & bottom dock.",
        description=(
            "Playful Jacaranda ceramic warmth with Kawaii personality, Bottom Dock, "
            "Morph workspaces, and companion."
        ),
        recommended_extensions=("hornero-capi", "hornero-emoji", "hornero-now-playing"),
        ws_from=1,
        ws_to=3,
    ),
    ShowcaseComposition(
        id="signal-night",
        name="Signal Night",
        personality="signal",
        theme="hornero-signal-night",
        layout_preset="cockpit",
        experience="signal",
        workspace_face="plate",
        wallpaper="hornero-signal-night/signal-grid-night.png",
        surface="dashboard",
        companion_visible=False,
        companion_line="",
        description=(
            "Precision instrument workspace with Signal personality, Cockpit dual bar, "
            "Plate workspaces, and live Signal scopes."
        ),
        recommended_extensions=("hornero-system-insight", "hornero-network-scope", "hornero-git-board"),
        ws_from=1,
        ws_to=4,
    ),
    ShowcaseComposition(
        id="professional-light",
        name="Professional Light",
        personality="quiet",
        theme="hornero-signal-day",
        layout_preset="hornero-left",
        experience="focus",
        workspace_face="minimal",
        wallpaper="hornero-signal-day/signal-grid-day.png",
        surface="desktop",
        companion_visible=False,
        companion_line="",
        description=(
            "Clean White Ceramic editorial workspace with Quiet personality, Focus mode, "
            "and Minimal workspace face."
        ),
        recommended_extensions=("hornero-agenda", "hornero-pomodoro", "hornero-world-clock"),
        ws_from=1,
        ws_to=2,
    ),
    ShowcaseComposition(
        id="studio",
        name="Studio",
        personality="signal",
        theme="hornero-signal-night",
        layout_preset="cockpit",
        experience="studio",
        workspace_face="trace",
        wallpaper="hornero-signal-night/signal-grid-night.png",
        surface="studio",
        companion_visible=False,
        companion_line="",
        description=(
            "Audio and creative production desk with Signal precision, Cockpit dual bars, "
            "Trace workspaces, and media/EQ surfaces."
        ),
        recommended_extensions=(
            "hornero-studio-audio",
            "hornero-audio-deck",
            "hornero-equalizer",
            "hornero-metronome",
        ),
        ws_from=1,
        ws_to=4,
    ),
    ShowcaseComposition(
        id="gaming",
        name="Gaming",
        personality="arcade",
        theme="hornero-signal-night",
        layout_preset="cockpit-clear",
        experience="gaming",
        workspace_face="cockpit",
        wallpaper="buenos-aires-nocturno/buenos-aires-skyline-night.jpg",
        surface="gaming",
        companion_visible=False,
        companion_line="",
        description=(
            "Retro-instrument Arcade desk with Cockpit Clear bars, Cockpit workspaces, "
            "Gaming mode, and performance/HUD telemetry."
        ),
        recommended_extensions=("hornero-gaming-hud", "hornero-game-library", "hornero-bitin"),
        ws_from=1,
        ws_to=5,
    ),
)

COMPOSITION_MAP: dict[str, ShowcaseComposition] = {c.id: c for c in SHOWCASE_COMPOSITIONS}


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _image_meta(path: Path) -> dict[str, Any]:
    with Image.open(path) as img:
        width, height = img.size
        gray = img.convert("L")
        arr = list(gray.getdata())
        mean_lum = round(sum(arr) / max(1, len(arr)), 3)
    return {
        "file": path.name,
        "path": str(path),
        "bytes": path.stat().st_size,
        "sha256": _file_sha256(path),
        "width": width,
        "height": height,
        "mean_luminance": mean_lum,
        "blank": mean_lum < 2.0 or mean_lum > 253.0,
    }


def _git_info(repo: Path | None) -> dict[str, Any]:
    if repo is None or not repo.exists():
        return {"present": False, "sha": None, "tag": None}
    sha = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--short=12", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    tag = subprocess.run(
        ["git", "-C", str(repo), "describe", "--tags", "--abbrev=0"],
        capture_output=True,
        text=True,
        check=False,
    )
    dirty = subprocess.run(
        ["git", "-C", str(repo), "status", "--porcelain"],
        capture_output=True,
        text=True,
        check=False,
    )
    return {
        "present": True,
        "sha": sha.stdout.strip() if sha.returncode == 0 else None,
        "tag": tag.stdout.strip() if tag.returncode == 0 else None,
        "dirty": bool(dirty.stdout.strip()) if dirty.returncode == 0 else None,
    }


def _deep_merge(target: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    for key, value in patch.items():
        if key.startswith("_"):
            continue
        if isinstance(value, dict) and isinstance(target.get(key), dict):
            _deep_merge(target[key], value)
        else:
            target[key] = value
    return target


def resolve_theme_scheme(theme_id: str, config_dir: Path | None) -> dict[str, Any] | None:
    """Resolve a non-built-in theme schema-v2 JSON from HorneroOS/config if available."""
    if config_dir is None:
        return None
    theme_json = config_dir / "profiles" / "themes" / theme_id / "theme.json"
    if not theme_json.is_file():
        return None
    raw = json.loads(theme_json.read_text(encoding="utf-8"))
    palette = raw.get("palette")
    if not isinstance(palette, dict):
        return None
    return {
        "schemaVersion": 2,
        "id": raw.get("id", theme_id),
        "mode": "light" if raw.get("mode") == "light" else "dark",
        "palette": palette,
        "terminal": raw.get("terminal", []),
    }


def resolve_wallpaper_path(
    comp: ShowcaseComposition, shell_dir: Path, config_dir: Path | None
) -> Path | None:
    if config_dir is not None:
        cfg_abs = config_dir.resolve()
        cand = cfg_abs / "assets" / "wallpapers" / comp.wallpaper
        if cand.is_file():
            return cand
        brand = cfg_abs / "assets" / "brand" / "wallpaper"
        if brand.is_dir():
            for p in sorted(brand.iterdir()):
                if p.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}:
                    return p
    fallback = shell_dir.resolve() / "assets" / "dino.png"
    if fallback.is_file():
        return fallback
    return None


def build_shell_config(
    comp: ShowcaseComposition, shell_dir: Path, wallpaper_path: Path | None
) -> dict[str, Any]:
    """Compose an isolated shell.json for a ShowcaseComposition without touching user config."""
    default_path = shell_dir / "config" / "shell.default.json"
    if not default_path.is_file():
        raise ShowcaseError(f"missing shell default config: {default_path}")
    data: dict[str, Any] = json.loads(default_path.read_text(encoding="utf-8"))

    preset_path = shell_dir / "presets" / f"{comp.layout_preset}.json"
    if not preset_path.is_file():
        raise ShowcaseError(f"missing layout preset {comp.layout_preset!r}: {preset_path}")
    preset = json.loads(preset_path.read_text(encoding="utf-8"))
    _deep_merge(data, preset)

    appearance = data.setdefault("appearance", {})
    appearance["personality"] = comp.personality
    appearance["theme"] = comp.theme
    appearance["reducedMotion"] = False
    appearance["motionProfile"] = "expressive" if comp.personality in {"kawaii", "arcade"} else "balanced"
    appearance["cozyChips"] = comp.personality in {"cozy", "kawaii"}
    atm = appearance.setdefault("atmosphere", {})
    atm["enabled"] = True
    atm["mascot"] = comp.companion_visible

    bar = data.setdefault("bar", {})
    bar["persistent"] = True
    ws_cfg = bar.setdefault("workspaces", {})
    ws_cfg["face"] = comp.workspace_face
    ws_cfg["activeIndicator"] = True
    ws_cfg["showUnoccupied"] = True

    bg = data.setdefault("background", {})
    bg["enabled"] = True
    bg["wallpaperEnabled"] = wallpaper_path is not None
    clock_cfg = bg.setdefault("desktopClock", {})
    clock_cfg["enabled"] = comp.surface == "desktop"
    clock_cfg["position"] = "top-right" if comp.layout_preset == "hornero-left" else "top-left"
    clock_cfg["scale"] = 1.15
    clock_cfg["background"] = {"enabled": True, "opacity": 0.88, "blur": False}
    clock_cfg["shadow"] = {"enabled": False, "opacity": 0.0, "blur": 0.0}

    if comp.recommended_extensions:
        plugins_cfg = data.setdefault("plugins", {})
        plugins_cfg["enabled"] = list(comp.recommended_extensions)

    return data


_HICOLOR_INDEX_THEME = """[Icon Theme]
Name=Hicolor
Comment=Fallback icon theme
Directories=scalable/apps

[scalable/apps]
MinSize=1
Size=48
MaxSize=512
Context=Applications
Type=Scalable
"""

_THUNAR_FOLDER_SVG = """<svg xmlns="http://www.w3.org/2000/svg" width="48" height="48" viewBox="0 0 48 48">
  <path d="M5 12c0-2.8 2.2-5 5-5h10.2c1.4 0 2.7.6 3.6 1.6L26.5 11H38c2.8 0 5 2.2 5 5v4H5v-8z" fill="#6D5BD0"/>
  <rect x="8" y="13" width="32" height="10" rx="3" fill="#F3F0FF"/>
  <rect x="5" y="16" width="38" height="25" rx="5" fill="#8E7DF2"/>
  <path d="M16 27h16c1.1 0 2 .9 2 2s-.9 2-2 2H16c-1.1 0-2-.9-2-2s.9-2 2-2z" fill="#EDE9FE"/>
</svg>
"""

_KITTY_TERMINAL_SVG = """<svg xmlns="http://www.w3.org/2000/svg" width="48" height="48" viewBox="0 0 48 48">
  <path d="M11 8l5 7h16l5-7 2 10v2H9V18l2-10z" fill="#8F4B00"/>
  <rect x="6" y="13" width="36" height="28" rx="6" fill="#1B1E22"/>
  <path d="M14 23l6 4.5-6 4.5" fill="none" stroke="#FFB650" stroke-width="3"
        stroke-linecap="round" stroke-linejoin="round"/>
  <path d="M24 32h10" fill="none" stroke="#E2E8F0" stroke-width="3" stroke-linecap="round"/>
</svg>
"""

_FIREFOX_GLOBE_SVG = """<svg xmlns="http://www.w3.org/2000/svg" width="48" height="48" viewBox="0 0 48 48">
  <circle cx="24" cy="24" r="19" fill="#FF7139"/>
  <circle cx="25" cy="25" r="12" fill="#5B4B8A"/>
  <path d="M12 19c4-5 11-7 17-5-4 1-7 4-8 8-2 5 1 10 6 12-7 2-15-2-17-9-.4-2 .2-4.2 2-6z" fill="#FF9400"/>
</svg>
"""

_CODE_EDITOR_SVG = """<svg xmlns="http://www.w3.org/2000/svg" width="48" height="48" viewBox="0 0 48 48">
  <rect x="6" y="6" width="36" height="36" rx="8" fill="#1E3A8A"/>
  <path d="M19 16l-7 8 7 8" fill="none" stroke="#60A5FA" stroke-width="3.2"
        stroke-linecap="round" stroke-linejoin="round"/>
  <path d="M29 16l7 8-7 8" fill="none" stroke="#60A5FA" stroke-width="3.2"
        stroke-linecap="round" stroke-linejoin="round"/>
  <path d="M26 14l-4 20" fill="none" stroke="#E0F2FE" stroke-width="2.8" stroke-linecap="round"/>
</svg>
"""

_DISCORD_BADGE_SVG = """<svg xmlns="http://www.w3.org/2000/svg" width="48" height="48" viewBox="0 0 48 48">
  <rect x="6" y="8" width="36" height="32" rx="10" fill="#5865F2"/>
  <circle cx="19" cy="24" r="3.5" fill="#FFFFFF"/>
  <circle cx="29" cy="24" r="3.5" fill="#FFFFFF"/>
  <path d="M17 32c4.5 2 9.5 2 14 0" fill="none" stroke="#FFFFFF" stroke-width="2.4" stroke-linecap="round"/>
</svg>
"""

_MPV_PLAYER_SVG = """<svg xmlns="http://www.w3.org/2000/svg" width="48" height="48" viewBox="0 0 48 48">
  <circle cx="24" cy="24" r="19" fill="#5E3580"/>
  <circle cx="24" cy="24" r="13" fill="#7C4DA3"/>
  <path d="M20 17l12 7-12 7V17z" fill="#F8FAFC"/>
</svg>
"""

_EXECUTABLE_FALLBACK_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="48" height="48" viewBox="0 0 48 48">\n'
    '  <rect x="7" y="7" width="34" height="34" rx="8" fill="#475569"/>\n'
    '  <rect x="13" y="13" width="22" height="22" rx="4" fill="#CBD5E1"/>\n'
    '  <circle cx="24" cy="24" r="5" fill="#475569"/>\n'
    "</svg>\n"
)

_STAGED_APP_ICONS: dict[str, str] = {
    "org.xfce.thunar": _THUNAR_FOLDER_SVG,
    "thunar": _THUNAR_FOLDER_SVG,
    "kitty": _KITTY_TERMINAL_SVG,
    "firefox": _FIREFOX_GLOBE_SVG,
    "code": _CODE_EDITOR_SVG,
    "discord": _DISCORD_BADGE_SVG,
    "mpv": _MPV_PLAYER_SVG,
    "application-x-executable": _EXECUTABLE_FALLBACK_SVG,
    "image-missing": _EXECUTABLE_FALLBACK_SVG,
}


def _stage_app_icons(data_home: Path) -> None:
    """Populate clean SVG icons in XDG_DATA_HOME/icons/hicolor and pixmaps for isolated renders."""
    hicolor_dir = data_home / "icons" / "hicolor"
    scalable_apps = hicolor_dir / "scalable" / "apps"
    pixmaps_dir = data_home / "pixmaps"
    scalable_apps.mkdir(parents=True, exist_ok=True)
    pixmaps_dir.mkdir(parents=True, exist_ok=True)
    (hicolor_dir / "index.theme").write_text(_HICOLOR_INDEX_THEME, encoding="utf-8")

    has_system_kitty_pixmap = any(
        Path(base, f"kitty{ext}").is_file()
        for base in ("/usr/local/share/pixmaps", "/usr/share/pixmaps")
        for ext in (".png", ".svg", ".xpm")
    )
    for icon_name, svg in _STAGED_APP_ICONS.items():
        (scalable_apps / f"{icon_name}.svg").write_text(svg, encoding="utf-8")
        if icon_name == "kitty" and has_system_kitty_pixmap:
            continue
        (pixmaps_dir / f"{icon_name}.svg").write_text(svg, encoding="utf-8")


def prepare_isolated_xdg(
    comp: ShowcaseComposition,
    root_dir: Path,
    shell_dir: Path,
    config_dir: Path | None,
    plugins_dir: Path | None,
    runtime_dir: Path,
) -> dict[str, str]:
    """Populate isolated XDG directories for one composition and return its process env."""
    cfg_home = root_dir / "xdg-config"
    state_home = root_dir / "xdg-state"
    data_home = root_dir / "xdg-data"
    cache_home = root_dir / "xdg-cache"
    home_dir = root_dir / "home"
    for path in (
        cfg_home / "hornero",
        state_home / "hornero" / "signal",
        state_home / "hornero" / "wallpaper",
        data_home / "hornero",
        cache_home / "hornero",
        home_dir,
    ):
        path.mkdir(parents=True, exist_ok=True)

    _stage_app_icons(data_home)

    wallpaper = resolve_wallpaper_path(comp, shell_dir, config_dir)
    shell_cfg = build_shell_config(comp, shell_dir, wallpaper)
    (cfg_home / "hornero" / "shell.json").write_text(json.dumps(shell_cfg, indent=2) + "\n", encoding="utf-8")

    if wallpaper is not None:
        (state_home / "hornero" / "wallpaper" / "path").write_text(str(wallpaper) + "\n", encoding="utf-8")

    (state_home / "hornero" / "experience.json").write_text(
        json.dumps(
            {
                "schemaVersion": 1,
                "mode": comp.experience,
                "previous": "everyday",
                "source": "cli",
                "auto": False,
                "changedAt": datetime.now(UTC).isoformat(),
                "studioAudioRestore": "",
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    scheme = resolve_theme_scheme(comp.theme, config_dir)
    if scheme is not None:
        (state_home / "hornero" / "signal" / "scheme.json").write_text(
            json.dumps(scheme, indent=2) + "\n", encoding="utf-8"
        )

    qml_paths = [
        p
        for p in (
            shell_dir / "build" / "qml",
            shell_dir / "plugin" / "qml",
        )
        if p.is_dir()
    ]
    base_data_dirs = os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share"
    env: dict[str, str] = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(home_dir),
        "XDG_CONFIG_HOME": str(cfg_home),
        "XDG_STATE_HOME": str(state_home),
        "XDG_DATA_HOME": str(data_home),
        "XDG_CACHE_HOME": str(cache_home),
        "XDG_DATA_DIRS": f"{data_home}{os.pathsep}{base_data_dirs}",
        "XDG_RUNTIME_DIR": str(runtime_dir),
        "QS_NO_RELOAD_POPUP": "1",
        "QT_LOGGING_RULES": "qt.qml.connections=false",
    }
    if qml_paths:
        env["QML2_IMPORT_PATH"] = os.pathsep.join(str(p) for p in qml_paths)
    if config_dir is not None and (config_dir / "assets" / "wallpapers").is_dir():
        env["HORNERO_WALLPAPERS_DIR"] = str(config_dir / "assets" / "wallpapers")
    if plugins_dir is not None and plugins_dir.is_dir():
        env["HORNERO_SYSTEM_PLUGINS_DIR"] = str(plugins_dir)
    return env


def _wrap_systemd_scope(cmd: list[str], child_env: dict[str, str]) -> tuple[list[str], dict[str, str]]:
    """Run ``cmd`` inside a resource-capped user scope when systemd user bus is available.

    ``systemd-run --user`` needs the host user bus from ``os.environ``, while the
    spawned child process receives only the isolated ``child_env`` via ``env -i``.
    """
    systemd_run = shutil.which("systemd-run")
    env_bin = shutil.which("env")
    if systemd_run and env_bin:
        scope_props = [
            "-p",
            "MemoryMax=1200M",
            "-p",
            "MemorySwapMax=0",
            "-p",
            "CPUQuota=60%",
            "-p",
            "TasksMax=64",
            "-p",
            "IOWeight=20",
        ]
        probe = subprocess.run(
            [systemd_run, "--user", "--scope", *scope_props, "true"],
            capture_output=True,
            text=True,
            check=False,
        )
        if probe.returncode == 0:
            env_args = [f"{k}={v}" for k, v in child_env.items()]
            nice_prefix: list[str] = []
            nice_bin = shutil.which("nice")
            ionice_bin = shutil.which("ionice")
            if nice_bin:
                nice_prefix.extend([nice_bin, "-n", "19"])
            if ionice_bin:
                nice_prefix.extend([ionice_bin, "-c", "3"])
            return (
                [
                    systemd_run,
                    "--user",
                    "--scope",
                    *scope_props,
                    "--",
                    *nice_prefix,
                    env_bin,
                    "-i",
                    *env_args,
                    *cmd,
                ],
                dict(os.environ),
            )
    return cmd, child_env


def probe_hyprland_headless() -> tuple[bool, str]:
    """Check whether an isolated headless Hyprland session can open a backend here."""
    for tool in ("Hyprland", "qs", "grim", "wf-recorder", "ffmpeg"):
        if not shutil.which(tool):
            return False, f"required tool missing on PATH: {tool}"

    runtime_dir = Path(tempfile.mkdtemp(prefix="hq-hp-"))
    runtime_dir.chmod(0o700)
    work_dir = Path(tempfile.mkdtemp(prefix="hq-hw-"))
    try:
        for d in ("home", "cfg", "state", "cache", "data"):
            (work_dir / d).mkdir(exist_ok=True)
        cfg = work_dir / "hyprland.lua"
        cfg.write_text(
            "hl.config({\n"
            "  debug = { disable_logs = false, enable_stdout_logs = true },\n"
            "  misc = { disable_hyprland_logo = true, disable_splash_rendering = true },\n"
            "})\n",
            encoding="utf-8",
        )
        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(work_dir / "home"),
            "XDG_RUNTIME_DIR": str(runtime_dir),
            "XDG_CONFIG_HOME": str(work_dir / "cfg"),
            "XDG_STATE_HOME": str(work_dir / "state"),
            "XDG_CACHE_HOME": str(work_dir / "cache"),
            "XDG_DATA_HOME": str(work_dir / "data"),
            "AQ_BACKENDS": "headless",
            "WLR_BACKENDS": "headless",
            "AQ_NO_ATOMIC": "1",
        }
        proc = subprocess.Popen(
            ["Hyprland", "--config", str(cfg)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            for _ in range(20):
                if proc.poll() is not None:
                    out = proc.stdout.read() if proc.stdout else ""
                    clean_out = re.sub(r"\x1b\[[0-9;]*m", "", out)
                    crit = [
                        ln.strip()
                        for ln in clean_out.splitlines()
                        if any(tok in ln for tok in ("CRIT", "ERR from aquamarine", "CBackend::create"))
                    ]
                    detail = "; ".join(crit[-3:]) if crit else f"Hyprland exited with code {proc.returncode}"
                    return False, detail
                socks = [
                    s for s in runtime_dir.glob("wayland-*") if not s.name.endswith(".lock") and s.is_socket()
                ]
                hypr_dir = runtime_dir / "hypr"
                sigs = [d.name for d in hypr_dir.iterdir() if d.is_dir()] if hypr_dir.exists() else []
                if socks and sigs:
                    return True, "headless Hyprland backend active"
                time.sleep(0.2)
            return False, "timed out waiting for headless Hyprland Wayland socket"
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=4)
    finally:
        shutil.rmtree(runtime_dir, ignore_errors=True)
        shutil.rmtree(work_dir, ignore_errors=True)


def _showcase_harness_qml() -> str:
    """Return the QML showcase stage rendered inside an isolated shell staging tree."""
    return """import QtQuick
import QtQuick.Window
import QtQuick.Layouts
import Quickshell
import qs.services
import qs.config
import qs.components
import qs.components.atmosphere
import qs.components.controls
import qs.components.widgets
import qs.modules.bar
import qs.modules.background
import qs.modules.companion
import qs.modules.dashboard

ShellRoot {
    id: root

    readonly property int sw: parseInt(Quickshell.env("HW") || "1920")
    readonly property int sh: parseInt(Quickshell.env("HH") || "1080")
    readonly property string outPng: Quickshell.env("HOUT_PNG") || ""
    readonly property string outPoster: Quickshell.env("HOUT_POSTER") || ""
    readonly property string frameDir: Quickshell.env("HFRAMES") || ""
    readonly property int frameMs: parseInt(Quickshell.env("HFRAMEMS") || "66")
    readonly property int frameCount: parseInt(Quickshell.env("HFRAMECOUNT") || "30")
    readonly property int wsTo: parseInt(Quickshell.env("WSTO") || "4")
    readonly property string wallPath: Quickshell.env("SHOWCASE_WALLPAPER") || ""
    readonly property string surfaceMode: Quickshell.env("SHOWCASE_SURFACE") || "desktop"
    readonly property string compTitle: Quickshell.env("SHOWCASE_TITLE") || "HorneroOS"
    readonly property string compDesc: Quickshell.env("SHOWCASE_DESC") || ""
    readonly property bool showCompanion: Quickshell.env("SHOWCASE_COMPANION") === "1"
    readonly property string companionLine: Quickshell.env("SHOWCASE_COMPANION_LINE") || ""
    readonly property string extSummary: Quickshell.env("SHOWCASE_EXTS") || ""
    readonly property var specs: Config.bar.barsFor("")

    property int frameIdx: 0
    property bool transitionStarted: false
    property real animPhase: 0.0

    PersistentProperties {
        id: dashVis
        property bool dashboard: true
        property bool launcher: false
        property bool session: false
        property bool sidebar: false
        property bool utilities: false
        property bool layoutPicker: false
    }

    PersistentProperties {
        id: dashState
        property int currentTab: 0
        property string currentTabKey: "dash"
        property date currentDate: new Date()
    }

    Window {
        id: win
        visible: true
        width: root.sw
        height: root.sh
        color: Signal.palette.ground

        Item {
            id: stage
            anchors.fill: parent

            Image {
                id: wallImg
                anchors.fill: parent
                visible: root.wallPath !== ""
                source: root.wallPath !== "" ? ("file://" + root.wallPath) : ""
                fillMode: Image.PreserveAspectCrop
                asynchronous: false
                smooth: true
            }

            Rectangle {
                anchors.fill: parent
                visible: root.wallPath === "" || wallImg.status !== Image.Ready
                gradient: Gradient {
                    orientation: Gradient.Vertical
                    GradientStop { position: 0.0; color: Signal.palette.ground }
                    GradientStop { position: 1.0; color: Signal.palette.sunken }
                }
            }

            // Subtle readability scrim when Dark or Gaming clear backdrop is active.
            Rectangle {
                anchors.fill: parent
                color: Signal.palette.ground
                opacity: root.surfaceMode === "desktop" ? 0.10 : 0.24
            }

            AtmosphereTexture {}

            // Desktop Clock for desktop compositions (Cozy, Kawaii, Professional Light).
            Loader {
                active: root.surfaceMode === "desktop" && Config.background.desktopClock.enabled
                anchors.top: parent.top
                anchors.right: Config.bar.positionFor("") === "left" ? parent.right : undefined
                anchors.left: Config.bar.positionFor("") !== "left" ? parent.left : undefined
                anchors.margins: 56
                anchors.topMargin: 48
                sourceComponent: DesktopClock {
                    wallpaper: wallImg
                    absX: 0
                    absY: 0
                }
            }

            // Cozy / Kawaii composition cards + personality chip strip on desktop.
            Item {
                visible: root.surfaceMode === "desktop"
                anchors.left: parent.left
                anchors.bottom: parent.bottom
                anchors.leftMargin: Config.bar.positionFor("") === "left" ? 104 : 64
                anchors.bottomMargin: Config.bar.positionFor("") === "bottom" ? 96 : 56
                width: 470
                height: cozyCol.implicitHeight + 32

                Rectangle {
                    anchors.fill: parent
                    color: Qt.alpha(Signal.palette.panel, 0.94)
                    radius: Appearance.personality.effectiveRounding.large
                    border.width: VisualTokens.borderWidth
                    border.color: VisualTokens.borderColor

                    AtmosphereLayer {
                        lampOrigin: "topLeft"
                        cornerRadius: parent.radius
                    }
                }

                ColumnLayout {
                    id: cozyCol
                    anchors.fill: parent
                    anchors.margins: 18
                    spacing: 10

                    RowLayout {
                        Layout.fillWidth: true
                        spacing: 8

                        Rectangle {
                            radius: Appearance.personality.effectiveRounding.small
                            color: Signal.palette.signalWell
                            border.width: 1
                            border.color: Signal.palette.signal
                            implicitWidth: badgeTxt.implicitWidth + 16
                            implicitHeight: badgeTxt.implicitHeight + 8

                            Text {
                                id: badgeTxt
                                anchors.centerIn: parent
                                text: "SHELL 2.0.0 · " + Appearance.personality.id.toUpperCase()
                                color: Signal.palette.onSignalWell
                                font.family: Appearance.font.family.mono
                                font.pixelSize: 11
                                font.bold: true
                            }
                        }

                        Rectangle {
                            radius: Appearance.personality.effectiveRounding.small
                            color: Signal.palette.cueWell
                            implicitWidth: faceTxt.implicitWidth + 14
                            implicitHeight: faceTxt.implicitHeight + 8

                            Text {
                                id: faceTxt
                                anchors.centerIn: parent
                                text: "face:" + Config.bar.workspaces.face + " · " + Experience.mode
                                color: Signal.palette.onCueWell
                                font.family: Appearance.font.family.mono
                                font.pixelSize: 11
                            }
                        }
                    }

                    Text {
                        Layout.fillWidth: true
                        text: root.compTitle
                        color: Signal.palette.ink
                        font.family: Appearance.font.family.sans
                        font.pixelSize: 22
                        font.bold: true
                    }

                    Text {
                        Layout.fillWidth: true
                        text: root.compDesc
                        color: Signal.palette.inkMuted
                        font.family: Appearance.font.family.sans
                        font.pixelSize: 13
                        wrapMode: Text.WordWrap
                    }

                    RowLayout {
                        Layout.fillWidth: true
                        spacing: 8
                        Repeater {
                            model: root.extSummary ? root.extSummary.split(",") : []
                            delegate: Rectangle {
                                required property string modelData
                                radius: (
                                    Appearance.personality.chipStyle === "kawaii"
                                    ? 14
                                    : Appearance.personality.effectiveRounding.small
                                )
                                color: Signal.palette.raised
                                border.width: 1
                                border.color: Signal.palette.rule
                                implicitWidth: chipLabel.implicitWidth + 14
                                implicitHeight: chipLabel.implicitHeight + 8
                                Text {
                                    id: chipLabel
                                    anchors.centerIn: parent
                                    text: modelData
                                    color: Signal.palette.ink
                                    font.family: Appearance.font.family.mono
                                    font.pixelSize: 11
                                }
                            }
                        }
                    }
                }
            }

            // Signal Night: real Dash instrument panel centered inside bars.
            Loader {
                active: root.surfaceMode === "dashboard"
                anchors.centerIn: parent
                sourceComponent: Item {
                    width: dashComp.implicitWidth + 32
                    height: dashComp.implicitHeight + 32

                    Rectangle {
                        anchors.fill: parent
                        color: Qt.alpha(Signal.palette.base, 0.95)
                        radius: Appearance.personality.effectiveRounding.normal
                        border.width: VisualTokens.borderWidth
                        border.color: VisualTokens.borderColor

                        AtmosphereLayer {
                            lampOrigin: "topRight"
                            cornerRadius: parent.radius
                        }
                    }

                    Dash {
                        id: dashComp
                        anchors.centerIn: parent
                        visibilities: dashVis
                        state: dashState
                        facePicker: null
                    }
                }
            }

            // Studio: Signal Media & Audio/Wave surfaces + Studio card.
            Loader {
                active: root.surfaceMode === "studio"
                anchors.centerIn: parent
                sourceComponent: ColumnLayout {
                    spacing: 16

                    Rectangle {
                        Layout.alignment: Qt.AlignHCenter
                        width: mediaComp.implicitWidth + 32
                        height: mediaComp.implicitHeight + 32
                        color: Qt.alpha(Signal.palette.base, 0.95)
                        radius: Appearance.personality.effectiveRounding.normal
                        border.width: VisualTokens.borderWidth
                        border.color: VisualTokens.borderColor

                        AtmosphereLayer {
                            lampOrigin: "topRight"
                            cornerRadius: parent.radius
                        }

                        Media {
                            id: mediaComp
                            anchors.centerIn: parent
                            visibilities: dashVis
                        }
                    }

                    Rectangle {
                        Layout.alignment: Qt.AlignHCenter
                        width: 968 + 32
                        height: 176
                        color: Qt.alpha(Signal.palette.panel, 0.95)
                        radius: Appearance.personality.effectiveRounding.normal
                        border.width: VisualTokens.borderWidth
                        border.color: VisualTokens.borderColor

                        RowLayout {
                            anchors.fill: parent
                            anchors.margins: 18
                            spacing: 20

                            ColumnLayout {
                                Layout.preferredWidth: 320
                                spacing: 6
                                Text {
                                    text: "STUDIO · PIPEWIRE QUANTUM 128 · 48 KHZ"
                                    color: Signal.palette.signal
                                    font.family: Appearance.font.family.mono
                                    font.pixelSize: 11
                                    font.bold: true
                                }
                                Text {
                                    text: root.compTitle
                                    color: Signal.palette.ink
                                    font.family: Appearance.font.family.sans
                                    font.pixelSize: 18
                                    font.bold: true
                                }
                                Text {
                                    text: root.extSummary.split(",").join(" · ")
                                    color: Signal.palette.inkMuted
                                    font.family: Appearance.font.family.mono
                                    font.pixelSize: 11
                                    wrapMode: Text.WordWrap
                                    Layout.fillWidth: true
                                }
                                SignalSeekBar {
                                    Layout.fillWidth: true
                                    Layout.preferredHeight: 36
                                    value: 0.25 + 0.55 * root.animPhase
                                    from: 0
                                    to: 1
                                    playing: true
                                }
                            }

                            SignalHistoryGraph {
                                Layout.fillWidth: true
                                Layout.fillHeight: true
                                window: 24
                                maxValue: 1.0
                                lineColor: Signal.palette.cue
                                samples: {
                                    const out = [];
                                    for (let i = 0; i < 24; i++) {
                                        const v = 0.45 + 0.35 * Math.sin(
                                            (i * 0.45) + (root.animPhase * Math.PI * 2)
                                        );
                                        out.push(Math.max(0.08, Math.min(0.95, v)));
                                    }
                                    return out;
                                }
                            }

                            LiquidGauge {
                                Layout.preferredWidth: 84
                                Layout.preferredHeight: 84
                                value: 0.64 + 0.18 * Math.sin(root.animPhase * Math.PI * 2)
                                waveActive: true
                                accessibleName: "DSP"
                            }
                        }
                    }
                }
            }

            // Gaming: Arcade HUD + Performance telemetry over Cockpit Clear.
            Loader {
                active: root.surfaceMode === "gaming"
                anchors.centerIn: parent
                sourceComponent: Item {
                    width: Math.min(1260, perfComp.implicitWidth + 32)
                    height: Math.min(920, perfComp.implicitHeight + 96)

                    Rectangle {
                        anchors.fill: parent
                        color: Qt.alpha(Signal.palette.base, 0.92)
                        radius: Appearance.personality.effectiveRounding.normal
                        border.width: VisualTokens.borderWidth
                        border.color: Signal.palette.signal

                        AtmosphereLayer {
                            lampOrigin: "topRight"
                            cornerRadius: parent.radius
                        }
                    }

                    ColumnLayout {
                        anchors.fill: parent
                        anchors.margins: 16
                        spacing: 12

                        RowLayout {
                            Layout.fillWidth: true
                            spacing: 12

                            Rectangle {
                                radius: Appearance.personality.effectiveRounding.small
                                color: Signal.palette.signalWell
                                border.width: 1
                                border.color: Signal.palette.signal
                                implicitWidth: gTag.implicitWidth + 16
                                implicitHeight: gTag.implicitHeight + 8
                                Text {
                                    id: gTag
                                    anchors.centerIn: parent
                                    text: "GAMING MODE · ARCADE · 120 FPS TARGET"
                                    color: Signal.palette.onSignalWell
                                    font.family: Appearance.font.family.mono
                                    font.pixelSize: 12
                                    font.bold: true
                                }
                            }

                            Text {
                                text: root.extSummary.split(",").join(" · ")
                                color: Signal.palette.inkMuted
                                font.family: Appearance.font.family.mono
                                font.pixelSize: 12
                            }
                        }

                        Performance {
                            id: perfComp
                            Layout.fillWidth: true
                            Layout.fillHeight: true
                        }
                    }
                }
            }

            // Frame ring + Bar slabs matching Drawers.qml framing.
            Item {
                anchors.fill: parent
                Repeater {
                    model: root.specs
                    delegate: Rectangle {
                        required property var modelData
                        readonly property bool vert: modelData.edge === "left" || modelData.edge === "right"
                        visible: (
                            Config.border.frameEnabled
                            && modelData.style === "attached"
                            && modelData.backdrop !== "clear"
                        )
                        color: Signal.surface(Signal.layer(Signal.palette.base, 1), "bar")
                        readonly property int th: Density.thickness(modelData.thickness)
                        x: modelData.edge === "right" ? root.sw - th : 0
                        y: modelData.edge === "bottom" ? root.sh - th : 0
                        width: vert ? th : root.sw
                        height: vert ? root.sh : th
                    }
                }
            }

            Repeater {
                model: root.specs
                delegate: Item {
                    id: barBox
                    required property var modelData
                    readonly property bool vert: modelData.edge === "left" || modelData.edge === "right"
                    readonly property int th: (
                        Density.thickness(modelData.thickness)
                        + (modelData.style === "attached" ? 0 : modelData.margin)
                    )
                    x: modelData.edge === "right" ? root.sw - th : 0
                    y: modelData.edge === "bottom" ? root.sh - th : 0
                    width: vert ? th : root.sw
                    height: vert ? root.sh : th

                    Bar {
                        anchors.fill: parent
                        screen: Quickshell.screens[0]
                        visibilities: dashVis
                        popouts: null
                        spec: barBox.modelData
                    }
                }
            }

            // Javi companion + speech bubble for Cozy & Kawaii compositions.
            Item {
                id: javiStage
                visible: root.showCompanion
                width: 240
                height: 240
                x: root.sw - width - 72
                y: (
                    root.sh - height
                    - (Config.bar.positionFor("") === "bottom" ? 92 : 42)
                    - Math.round(Math.sin(root.animPhase * Math.PI * 2) * 8)
                )

                Bubble {
                    anchors.bottom: javiSprite.top
                    anchors.bottomMargin: 8
                    anchors.right: javiSprite.right
                    text: root.companionLine
                    shown: root.showCompanion
                    theme: Appearance.personality.id === "kawaii" ? "pampa" : "dark"
                    kind: "tip"
                    flip: true
                    maxWidth: 260
                }

                Image {
                    id: javiSprite
                    anchors.right: parent.right
                    anchors.bottom: parent.bottom
                    width: 128
                    height: 128
                    fillMode: Image.PreserveAspectFit
                    smooth: true
                    source: Companion.frameSource("default", root.transitionStarted ? "greet" : "idle")
                }
            }
        }

        Timer {
            id: settleTimer
            interval: 2600
            running: true
            onTriggered: {
                stage.grabToImage(function(res) {
                    if (root.outPng)
                        res.saveToFile(root.outPng);
                    if (root.outPoster)
                        res.saveToFile(root.outPoster);
                    root.transitionStarted = true;
                    Hypr.harnessWs = root.wsTo;
                    captureTimer.start();
                });
            }
        }

        Timer {
            id: captureTimer
            interval: root.frameMs
            repeat: true
            onTriggered: {
                const idx = root.frameIdx++;
                root.animPhase = Math.min(1.0, idx / Math.max(1, root.frameCount - 1));
                if (idx >= root.frameCount) {
                    stop();
                    Qt.quit();
                    return;
                }
                const framePath = root.frameDir + "/frame-" + String(idx).padStart(4, "0") + ".png";
                stage.grabToImage(function(res) {
                    res.saveToFile(framePath);
                    if (idx === root.frameCount - 1)
                        Qt.quit();
                });
            }
        }
    }
}
"""


def _build_offscreen_shell_tree(shell_dir: Path, dest: Path) -> None:
    """Create a read-only-derived staged copy of HorneroOS/shell for offscreen showcase."""
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True, exist_ok=True)
    rsync = shutil.which("rsync")
    if not rsync:
        raise ShowcaseError("rsync is required to stage the isolated shell tree")
    proc = subprocess.run(
        [
            rsync,
            "-a",
            "--exclude",
            ".git",
            "--exclude",
            "tests",
            "--exclude",
            "docs",
            "--exclude",
            "build",
            "--exclude",
            "assets/companion/sources",
            "--exclude",
            "assets/companion/preview",
            f"{shell_dir}/",
            f"{dest}/",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise ShowcaseError(f"rsync failed staging shell tree: {proc.stderr.strip()}")

    density = dest / "services" / "Density.qml"
    density.write_text(
        re.sub(
            r"readonly property real screenHeight:.*",
            'readonly property real screenHeight: parseInt(Quickshell.env("HH") || "1080")',
            density.read_text(encoding="utf-8"),
        ),
        encoding="utf-8",
    )

    for name in ("Notifs.qml", "IdleInhibitor.qml", "Experience.qml"):
        svc = dest / "services" / name
        txt = svc.read_text(encoding="utf-8")
        txt = re.sub(r"window: PanelWindow \{.*?\n        \}\n", "window: null\n", txt, flags=re.S)
        txt = txt.replace("PanelWindow {", "Item {")
        txt = re.sub(r'\n\s*color: "transparent"\n', "\n", txt)
        txt = re.sub(r"\n\s*mask: Region \{\}\n", "\n", txt)
        svc.write_text(txt, encoding="utf-8")

    compositor = dest / "services" / "Compositor.qml"
    ctxt = compositor.read_text(encoding="utf-8")
    ctxt = ctxt.replace(
        "return isHyprland ? Hypr.workspaces.values : [];",
        "return [{id:1,lastIpcObject:{windows:2}},{id:2,lastIpcObject:{windows:1}},"
        "{id:3,lastIpcObject:{windows:0}},{id:4,lastIpcObject:{windows:4}},"
        "{id:5,lastIpcObject:{windows:1},urgent:true}];",
    )
    ctxt = ctxt.replace(
        "return isHyprland ? Hypr.toplevels.values.filter("
        "window => window.workspace?.id === workspaceId) : [];",
        "return ({1:['firefox','kitty'],2:['code'],4:['firefox','kitty','discord','thunar'],"
        "5:['mpv']}[workspaceId] || []).map(c => ({lastIpcObject:{class:c}}));",
    )
    ctxt = ctxt.replace(
        "return isHyprland && (workspace.lastIpcObject?.windows ?? 0) > 0;",
        "return (workspace.lastIpcObject?.windows ?? 0) > 0;",
    )
    compositor.write_text(ctxt, encoding="utf-8")

    hypr = dest / "services" / "Hypr.qml"
    htxt = hypr.read_text(encoding="utf-8")
    htxt = htxt.replace("focusedWorkspace?.id ?? 1", "root.harnessWs")
    htxt = htxt.replace(
        "    id: root\n",
        "    id: root\n"
        "    property int harnessWs: parseInt(Quickshell.env('WSACTIVE') || '1')\n"
        "    property bool harnessSpecial: Quickshell.env('WSSPECIAL') === '1'\n"
        "    property var harnessStrips: []\n",
        1,
    )
    hypr.write_text(htxt, encoding="utf-8")

    ws = dest / "modules" / "bar" / "components" / "workspaces" / "Workspaces.qml"
    wtxt = ws.read_text(encoding="utf-8")
    wtxt = wtxt.replace(
        "readonly property bool onSpecial: Compositor.isSpecialWorkspaceActive("
        "screen, Config.bar.workspaces.perMonitorWorkspaces)",
        "readonly property bool onSpecial: Hypr.harnessSpecial",
    )
    wtxt = wtxt.replace(
        "    readonly property var activeWsId: Compositor.activeWorkspaceIdForScreen("
        "screen, Config.bar.workspaces.perMonitorWorkspaces)\n",
        "    readonly property var activeWsId: Hypr.harnessWs\n",
    )
    wtxt = wtxt.replace(
        "    readonly property var visibleElsewhere: Compositor.workspacesVisibleElsewhere(screen)\n",
        "    readonly property var visibleElsewhere: ({4: true})\n",
    )
    ws.write_text(wtxt, encoding="utf-8")

    (dest / "components" / "StyledClippingRect.qml").write_text(
        "import QtQuick\nRectangle {\n    id: root\n    color: 'transparent'\n}\n",
        encoding="utf-8",
    )
    cicon = dest / "components" / "effects" / "ColouredIcon.qml"
    ct = cicon.read_text(encoding="utf-8")
    ct = re.sub(
        r"    layer\.enabled: true\n    layer\.effect: Colouriser \{.*?\n    \}\n",
        "    layer.enabled: false\n",
        ct,
        flags=re.S,
    )
    cicon.write_text(ct, encoding="utf-8")

    (dest / "shell.qml").write_text(_showcase_harness_qml(), encoding="utf-8")


def encode_clip_pair(frames_pattern: Path, mp4_out: Path, webm_out: Path, fps: int = DEFAULT_FPS) -> None:
    """Encode an ordered PNG frame pattern into H.264 MP4 and VP9 WebM."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise ShowcaseError("ffmpeg is required on PATH to encode showcase videos")

    mp4_cmd = [
        ffmpeg,
        "-y",
        "-v",
        "error",
        "-threads",
        "2",
        "-filter_threads",
        "2",
        "-framerate",
        str(fps),
        "-i",
        str(frames_pattern),
        "-c:v",
        "libx264",
        "-threads",
        "2",
        "-pix_fmt",
        "yuv420p",
        "-preset",
        "medium",
        "-crf",
        "20",
        "-movflags",
        "+faststart",
        str(mp4_out),
    ]
    proc_mp4 = subprocess.run(mp4_cmd, capture_output=True, text=True, check=False)
    if proc_mp4.returncode != 0 or not mp4_out.is_file() or mp4_out.stat().st_size == 0:
        raise ShowcaseError(f"ffmpeg MP4 encode failed: {proc_mp4.stderr.strip()}")

    webm_cmd = [
        ffmpeg,
        "-y",
        "-v",
        "error",
        "-threads",
        "2",
        "-filter_threads",
        "2",
        "-framerate",
        str(fps),
        "-i",
        str(frames_pattern),
        "-c:v",
        "libvpx-vp9",
        "-threads",
        "2",
        "-pix_fmt",
        "yuv420p",
        "-crf",
        "32",
        "-b:v",
        "0",
        "-row-mt",
        "1",
        str(webm_out),
    ]
    proc_webm = subprocess.run(webm_cmd, capture_output=True, text=True, check=False)
    if proc_webm.returncode != 0 or not webm_out.is_file() or webm_out.stat().st_size == 0:
        raise ShowcaseError(f"ffmpeg WebM encode failed: {proc_webm.stderr.strip()}")


def verify_showcase_video(video_path: Path, fps: float = float(DEFAULT_FPS)) -> dict[str, Any]:
    """Verify via perf_motion.analyze_video that a showcase video has zero blank mid-transition frames."""
    try:
        analysis = analyze_video(video_path, fps=fps)
    except PerfMotionError as exc:
        raise ShowcaseError(f"perf_motion verification failed for {video_path.name}: {exc}") from exc
    blank_events = [e for e in analysis.get("flicker_events", []) if e.get("kind") == "blank-mid-transition"]
    if blank_events:
        raise ShowcaseError(
            f"{video_path.name} failed zero-blank-frame check: "
            f"{len(blank_events)} blank-mid-transition event(s)"
        )
    return {
        "frames": analysis["frames"],
        "fps": analysis["fps"],
        "settled_frame_index": analysis["settled_frame_index"],
        "flicker_count": analysis["flicker_count"],
        "blank_mid_transition_count": len(blank_events),
        "flicker_events": analysis["flicker_events"],
    }


def _capture_offscreen_composition(
    comp: ShowcaseComposition,
    staged_tree: Path,
    shell_dir: Path,
    config_dir: Path | None,
    plugins_dir: Path | None,
    out_dir: Path,
    width: int,
    height: int,
    fps: int,
    duration_s: float,
) -> dict[str, Any]:
    qs = shutil.which("qs")
    dbus_run = shutil.which("dbus-run-session")
    if not qs or not dbus_run:
        raise ShowcaseError("qs and dbus-run-session are required for offscreen showcase capture")

    comp_dir = out_dir / comp.id
    comp_dir.mkdir(parents=True, exist_ok=True)
    frames_dir = comp_dir / "frames"
    if frames_dir.exists():
        shutil.rmtree(frames_dir)
    frames_dir.mkdir(parents=True, exist_ok=True)

    png_path = comp_dir / f"{comp.id}.png"
    poster_path = comp_dir / f"{comp.id}-poster.png"
    mp4_path = comp_dir / f"{comp.id}.mp4"
    webm_path = comp_dir / f"{comp.id}.webm"
    log_path = comp_dir / "capture.log"

    runtime_dir = Path(tempfile.mkdtemp(prefix="hq-rt-"))
    runtime_dir.chmod(0o700)
    xdg_work = Path(tempfile.mkdtemp(prefix="hq-xdg-"))
    try:
        env = prepare_isolated_xdg(comp, xdg_work, shell_dir, config_dir, plugins_dir, runtime_dir)
        wallpaper = resolve_wallpaper_path(comp, shell_dir, config_dir)
        frame_count = max(12, round(duration_s * fps))
        frame_ms = max(33, round(1000 / fps))
        env.update(
            {
                "QT_QPA_PLATFORM": "offscreen",
                "LIBGL_ALWAYS_SOFTWARE": "1",
                "LP_NUM_THREADS": "2",
                "HW": str(width),
                "HH": str(height),
                "HOUT_PNG": str(png_path),
                "HOUT_POSTER": str(poster_path),
                "HFRAMES": str(frames_dir),
                "HFRAMEMS": str(frame_ms),
                "HFRAMECOUNT": str(frame_count),
                "WSACTIVE": str(comp.ws_from),
                "WSTO": str(comp.ws_to),
                "SHOWCASE_WALLPAPER": str(wallpaper) if wallpaper else "",
                "SHOWCASE_SURFACE": comp.surface,
                "SHOWCASE_TITLE": comp.name,
                "SHOWCASE_DESC": comp.description,
                "SHOWCASE_COMPANION": "1" if comp.companion_visible else "0",
                "SHOWCASE_COMPANION_LINE": comp.companion_line,
                "SHOWCASE_EXTS": ",".join(comp.recommended_extensions),
            }
        )
        cmd, run_env = _wrap_systemd_scope(
            [dbus_run, "--", qs, "-p", str(staged_tree), "--no-duplicate"], env
        )
        proc = subprocess.run(cmd, env=run_env, capture_output=True, text=True, timeout=90, check=False)
        log_text = re.sub(r"\x1b\[[0-9;]*m", "", proc.stdout + proc.stderr)
        log_path.write_text(log_text, encoding="utf-8")
        if not png_path.is_file() or png_path.stat().st_size == 0:
            raise ShowcaseError(
                f"{comp.id}: offscreen qs did not produce {png_path.name}; tail:\n{log_text[-1200:]}"
            )
        captured_frames = sorted(frames_dir.glob("frame-*.png"))
        if len(captured_frames) < 2:
            raise ShowcaseError(f"{comp.id}: expected >=2 transition frames, got {len(captured_frames)}")

        encode_clip_pair(frames_dir / "frame-%04d.png", mp4_path, webm_path, fps=fps)
    finally:
        shutil.rmtree(runtime_dir, ignore_errors=True)
        shutil.rmtree(xdg_work, ignore_errors=True)

    mp4_perf = verify_showcase_video(mp4_path, fps=float(fps))
    webm_perf = verify_showcase_video(webm_path, fps=float(fps))
    png_info = _image_meta(png_path)
    poster_info = _image_meta(poster_path)
    if png_info["blank"]:
        raise ShowcaseError(
            f"{comp.id}: captured hero PNG is blank (mean_luminance={png_info['mean_luminance']})"
        )

    # Keep final deliverables clean; remove intermediate frame PNGs after encoding and verification.
    shutil.rmtree(frames_dir, ignore_errors=True)

    return {
        **asdict(comp),
        "recommended_extensions": list(comp.recommended_extensions),
        "capture_method": "offscreen-quickshell",
        "environment": "offscreen/no-hardware",
        "png": png_info,
        "poster": poster_info,
        "mp4": {
            "file": mp4_path.name,
            "path": str(mp4_path),
            "bytes": mp4_path.stat().st_size,
            "sha256": _file_sha256(mp4_path),
            "fps": fps,
            "perf_motion": mp4_perf,
        },
        "webm": {
            "file": webm_path.name,
            "path": str(webm_path),
            "bytes": webm_path.stat().st_size,
            "sha256": _file_sha256(webm_path),
            "fps": fps,
            "perf_motion": webm_perf,
        },
        "log": str(log_path),
    }


def _capture_hyprland_composition(
    comp: ShowcaseComposition,
    shell_dir: Path,
    config_dir: Path | None,
    plugins_dir: Path | None,
    out_dir: Path,
    width: int,
    height: int,
    fps: int,
    duration_s: float,
) -> dict[str, Any]:
    """Capture one composition inside a real isolated headless Hyprland + qs session."""
    comp_dir = out_dir / comp.id
    comp_dir.mkdir(parents=True, exist_ok=True)
    png_path = comp_dir / f"{comp.id}.png"
    poster_path = comp_dir / f"{comp.id}-poster.png"
    mp4_path = comp_dir / f"{comp.id}.mp4"
    webm_path = comp_dir / f"{comp.id}.webm"
    raw_mp4 = comp_dir / f"{comp.id}-raw.mp4"
    log_path = comp_dir / "capture.log"

    runtime_dir = Path(tempfile.mkdtemp(prefix="hq-rt-"))
    runtime_dir.chmod(0o700)
    xdg_work = Path(tempfile.mkdtemp(prefix="hq-xdg-"))
    try:
        env = prepare_isolated_xdg(comp, xdg_work, shell_dir, config_dir, plugins_dir, runtime_dir)
        env.update(
            {
                "AQ_BACKENDS": "headless",
                "WLR_BACKENDS": "headless",
                "AQ_NO_ATOMIC": "1",
            }
        )
        cfg = xdg_work / "hyprland.lua"
        cfg.write_text(
            "hl.config({\n"
            f"  monitor = 'HEADLESS-2,{width}x{height}@60,0x0,1',\n"
            "  misc = { disable_hyprland_logo = true, disable_splash_rendering = true },\n"
            "})\n",
            encoding="utf-8",
        )
        h_proc = subprocess.Popen(
            ["Hyprland", "--config", str(cfg)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            way_sock = ""
            sig = ""
            for _ in range(30):
                if h_proc.poll() is not None:
                    raise ShowcaseError(f"Hyprland exited early ({h_proc.returncode})")
                socks = [
                    s for s in runtime_dir.glob("wayland-*") if not s.name.endswith(".lock") and s.is_socket()
                ]
                hypr_dir = runtime_dir / "hypr"
                sigs = [d.name for d in hypr_dir.iterdir() if d.is_dir()] if hypr_dir.exists() else []
                if socks and sigs:
                    way_sock = socks[0].name
                    sig = sigs[0]
                    break
                time.sleep(0.2)
            if not way_sock or not sig:
                raise ShowcaseError("timed out waiting for headless Hyprland socket")

            session_env = dict(env, WAYLAND_DISPLAY=way_sock, HYPRLAND_INSTANCE_SIGNATURE=sig)
            subprocess.run(
                ["hyprctl", "output", "create", "headless", "HEADLESS-2"],
                env=session_env,
                check=False,
                capture_output=True,
            )
            time.sleep(0.4)
            qs_cmd, qs_run_env = _wrap_systemd_scope(
                ["dbus-run-session", "--", "qs", "-p", str(shell_dir), "--no-duplicate"], session_env
            )
            qs_log = (comp_dir / "qs.log").open("w", encoding="utf-8")
            q_proc = subprocess.Popen(qs_cmd, env=qs_run_env, stdout=qs_log, stderr=subprocess.STDOUT)
            try:
                time.sleep(2.5)
                if comp.companion_visible:
                    subprocess.run(
                        ["qs", "-p", str(shell_dir), "ipc", "call", "companion", "summon"],
                        env=session_env,
                        check=False,
                        capture_output=True,
                    )
                if comp.surface == "dashboard":
                    subprocess.run(
                        ["qs", "-p", str(shell_dir), "ipc", "call", "drawers", "toggle", "dashboard"],
                        env=session_env,
                        check=False,
                        capture_output=True,
                    )
                time.sleep(0.8)
                subprocess.run(["grim", str(png_path)], env=session_env, check=True)
                shutil.copyfile(png_path, poster_path)

                rec = subprocess.Popen(
                    ["wf-recorder", "-f", str(raw_mp4), "-c", "libx264"],
                    env=session_env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                )
                try:
                    time.sleep(0.4)
                    subprocess.run(
                        ["hyprctl", "dispatch", "workspace", str(comp.ws_to)],
                        env=session_env,
                        check=False,
                        capture_output=True,
                    )
                    time.sleep(max(0.8, duration_s))
                finally:
                    rec.terminate()
                    rec.wait(timeout=5)
            finally:
                q_proc.terminate()
                try:
                    q_proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    q_proc.kill()
                    q_proc.wait(timeout=5)
                qs_log.close()
        finally:
            if h_proc.poll() is None:
                h_proc.terminate()
                try:
                    h_proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    h_proc.kill()
                    h_proc.wait(timeout=5)

        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise ShowcaseError("ffmpeg required to transcode wf-recorder capture")
        subprocess.run(
            [
                ffmpeg,
                "-y",
                "-v",
                "error",
                "-threads",
                "2",
                "-filter_threads",
                "2",
                "-i",
                str(raw_mp4),
                "-vf",
                f"fps={fps},scale={width}:{height}",
                "-c:v",
                "libx264",
                "-threads",
                "2",
                "-pix_fmt",
                "yuv420p",
                "-movflags",
                "+faststart",
                str(mp4_path),
            ],
            check=True,
        )
        subprocess.run(
            [
                ffmpeg,
                "-y",
                "-v",
                "error",
                "-threads",
                "2",
                "-filter_threads",
                "2",
                "-i",
                str(raw_mp4),
                "-vf",
                f"fps={fps},scale={width}:{height}",
                "-c:v",
                "libvpx-vp9",
                "-threads",
                "2",
                "-pix_fmt",
                "yuv420p",
                "-crf",
                "32",
                "-b:v",
                "0",
                str(webm_path),
            ],
            check=True,
        )
        raw_mp4.unlink(missing_ok=True)
    finally:
        shutil.rmtree(runtime_dir, ignore_errors=True)
        shutil.rmtree(xdg_work, ignore_errors=True)

    log_path.write_text("captured via headless Hyprland + grim + wf-recorder\n", encoding="utf-8")
    mp4_perf = verify_showcase_video(mp4_path, fps=float(fps))
    webm_perf = verify_showcase_video(webm_path, fps=float(fps))
    return {
        **asdict(comp),
        "recommended_extensions": list(comp.recommended_extensions),
        "capture_method": "hyprland-headless",
        "environment": "wayland/headless-hyprland",
        "png": _image_meta(png_path),
        "poster": _image_meta(poster_path),
        "mp4": {
            "file": mp4_path.name,
            "path": str(mp4_path),
            "bytes": mp4_path.stat().st_size,
            "sha256": _file_sha256(mp4_path),
            "fps": fps,
            "perf_motion": mp4_perf,
        },
        "webm": {
            "file": webm_path.name,
            "path": str(webm_path),
            "bytes": webm_path.stat().st_size,
            "sha256": _file_sha256(webm_path),
            "fps": fps,
            "perf_motion": webm_perf,
        },
        "log": str(log_path),
    }


def _merge_manifest_compositions(
    manifest_path: Path, new_items: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Merge newly captured composition entries into an existing manifest.json in canonical order."""
    by_id: dict[str, dict[str, Any]] = {}
    if manifest_path.is_file():
        try:
            existing = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            existing = None
        if isinstance(existing, dict) and isinstance(existing.get("compositions"), list):
            for entry in existing["compositions"]:
                if isinstance(entry, dict) and isinstance(entry.get("id"), str):
                    by_id[entry["id"]] = entry
    for item in new_items:
        cid = item.get("id")
        if isinstance(cid, str):
            by_id[cid] = item

    ordered: list[dict[str, Any]] = []
    seen: set[str] = set()
    for comp in SHOWCASE_COMPOSITIONS:
        if comp.id in by_id:
            ordered.append(by_id[comp.id])
            seen.add(comp.id)
    for cid, entry in by_id.items():
        if cid not in seen:
            ordered.append(entry)
    return ordered


def run_showcase(
    shell_dir: Path,
    out_dir: Path,
    *,
    config_dir: Path | None = None,
    plugins_dir: Path | None = None,
    backend: str = "auto",
    composition_ids: list[str] | None = None,
    preserve_existing: bool = False,
    width: int = DEFAULT_WIDTH,
    height: int = DEFAULT_HEIGHT,
    fps: int = DEFAULT_FPS,
    duration_s: float = DEFAULT_DURATION_S,
) -> dict[str, Any]:
    """Run the Shell 2.0.0 showcase capture pipeline and write manifest.json."""
    if backend not in {"auto", "hyprland-headless", "offscreen"}:
        raise ShowcaseError(f"unknown backend {backend!r}")
    shell_dir = shell_dir.resolve()
    out_dir = out_dir.resolve()
    config_dir = config_dir.resolve() if config_dir is not None else None
    plugins_dir = plugins_dir.resolve() if plugins_dir is not None else None
    if not shell_dir.is_dir() or not (shell_dir / "shell.qml").is_file():
        raise ShowcaseError(f"shell checkout not found at {shell_dir}")

    selected: list[ShowcaseComposition] = []
    if composition_ids:
        seen_ids: set[str] = set()
        for cid in composition_ids:
            if cid not in COMPOSITION_MAP:
                raise ShowcaseError(f"unknown showcase composition {cid!r}")
            if cid not in seen_ids:
                selected.append(COMPOSITION_MAP[cid])
                seen_ids.add(cid)
    else:
        selected = list(SHOWCASE_COMPOSITIONS)

    out_dir.mkdir(parents=True, exist_ok=True)
    fallback_reason: str | None = None
    active_backend = backend
    if backend == "auto":
        ok, detail = probe_hyprland_headless()
        if ok:
            active_backend = "hyprland-headless"
        else:
            active_backend = "offscreen"
            fallback_reason = detail
    elif backend == "hyprland-headless":
        ok, detail = probe_hyprland_headless()
        if not ok:
            raise ShowcaseError(f"hyprland-headless requested but unavailable: {detail}")

    items: list[dict[str, Any]] = []
    if active_backend == "offscreen":
        staged_work = Path(tempfile.mkdtemp(prefix="hq-showcase-tree-"))
        try:
            _build_offscreen_shell_tree(shell_dir, staged_work)
            for comp in selected:
                items.append(
                    _capture_offscreen_composition(
                        comp,
                        staged_work,
                        shell_dir,
                        config_dir,
                        plugins_dir,
                        out_dir,
                        width,
                        height,
                        fps,
                        duration_s,
                    )
                )
        finally:
            shutil.rmtree(staged_work, ignore_errors=True)
    else:
        for comp in selected:
            items.append(
                _capture_hyprland_composition(
                    comp,
                    shell_dir,
                    config_dir,
                    plugins_dir,
                    out_dir,
                    width,
                    height,
                    fps,
                    duration_s,
                )
            )

    manifest_path = out_dir / "manifest.json"
    compositions = _merge_manifest_compositions(manifest_path, items) if preserve_existing else items
    manifest: dict[str, Any] = {
        "schema": SCHEMA,
        "generated_at": datetime.now(UTC).isoformat(),
        "product": {
            "shell_release": "2.0.0",
            "shell": _git_info(shell_dir),
            "config": _git_info(config_dir),
            "plugins": _git_info(plugins_dir),
        },
        "capture_method": ("offscreen-quickshell" if active_backend == "offscreen" else "hyprland-headless"),
        "environment": (
            "offscreen/no-hardware" if active_backend == "offscreen" else "wayland/headless-hyprland"
        ),
        "fallback_reason": fallback_reason,
        "limitations": OFFSCREEN_LIMITATIONS if active_backend == "offscreen" else HYPRLAND_LIMITATIONS,
        "resolution": {"width": width, "height": height},
        "fps": fps,
        "compositions": compositions,
    }
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest
