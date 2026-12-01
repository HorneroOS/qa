"""Contract and integration tests for Milestone M4 Living Desktop QA extensions & scenarios."""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import subprocess
from pathlib import Path
from typing import Any, cast

import pytest
import yaml
from PIL import Image

from hornero_qa.cli import main
from hornero_qa.engines.native import ProbeResult
from hornero_qa.evidence import Bundle, load_bundle
from hornero_qa.media import MediaError
from hornero_qa.media import export as export_media
from hornero_qa.runner import (
    RunOptions,
    _Attempt,
    _motion_profile_command,
    _resolution_sync_command,
    run_once,
)
from hornero_qa.scenario import REPO_ROOT, ScenarioError, load, parse
from hornero_qa.state import QAState
from hornero_qa.taxonomy import FailureClass, QAError

SCENARIOS_DIR = REPO_ROOT / "scenarios"
TRIAGE_PATH = REPO_ROOT / "docs" / "scenario-triage.yaml"

CANONICAL_20_FLOWS = (
    "flows/flow-01-motion-profiles",
    "flows/flow-02-bar-presets-popouts",
    "flows/flow-03-diagonal-wallpaper-carousel",
    "flows/flow-04-circular-gpu-wallpaper-reveal",
    "flows/flow-05-wallpaper-discovery-slideshow",
    "flows/flow-06-themes-chromatic-light-dark",
    "flows/flow-07-bluetooth-radar-and-list",
    "flows/flow-08-wifi-signal-and-battery-ring",
    "flows/flow-09-liquid-volume-mixer-and-eq",
    "flows/flow-10-media-vinyl-lyrics-cava",
    "flows/flow-11-temporal-orbital-clock-calendar",
    "flows/flow-12-displays-visual-map-15s-rollback",
    "flows/flow-13-workstation-insights-privacy",
    "flows/flow-14-launcher-fx-websearch-apps",
    "flows/flow-15-areapicker-ocr-and-color",
    "flows/flow-16-notifications-osd-and-lock",
    "flows/flow-17-welcome-explore-and-keybinds",
    "flows/flow-18-companions-pixelart-and-plugins",
    "flows/flow-19-multimonitor-portrait-4k-hidpi",
    "flows/flow-20-compositor-parity-niri-a11y",
)

MATRIX_EXPANSION_IDS = (
    "themes/signal-alabaster-and-chromatic",
    "layouts/gallery-floating-island",
    "layouts/gallery-productivity",
    "visual/portrait-1080x1920",
    "motion/profiles-matrix",
    "compositors/niri-living-desktop-parity",
    "compositors/niri-multimonitor",
)

ALL_16_BAR_PRESETS = (
    "classic-top",
    "cockpit",
    "cockpit-clear",
    "cozy-minimal",
    "floating-island",
    "horizon",
    "islands",
    "minimal-top",
    "productivity",
    "studio",
    "gaming",
    "classic-bottom",
    "dock-bottom",
    "hornero-left",
    "minimal-left",
    "hornero-right",
)

MINIMAL_BASE = """
id: smoke/m4-test
purpose: Verify M4 schema extensions cleanly.
instruction: Exercise setup and recording fields.
proof:
  - probe: {run: "true"}
"""


# ------------------------------------------------------------------ Schema --
@pytest.mark.parametrize("profile", ["expressive", "balanced", "performance", "reduced"])
def test_schema_accepts_motion_profile(profile: str) -> None:
    text = MINIMAL_BASE + f"setup:\n  motion_profile: {profile}\n"
    sc = parse(text)
    assert sc.motion_profile == profile


def test_schema_accepts_setup_resolution_and_overrides_property() -> None:
    text = MINIMAL_BASE + "requires:\n  resolution: 1280x800\nsetup:\n  resolution: 1080x1920\n"
    sc = parse(text)
    assert sc.resolution == (1080, 1920)


def test_schema_accepts_record_block() -> None:
    text = (
        MINIMAL_BASE
        + "record:\n  enabled: true\n  profile: youtube-fhd\n  fps: 60\n  output_name: flow-01.mkv\n"
    )
    sc = parse(text)
    assert sc.record_enabled is True
    assert sc.record == {
        "enabled": True,
        "profile": "youtube-fhd",
        "fps": 60,
        "output_name": "flow-01.mkv",
    }


@pytest.mark.parametrize(
    ("patch", "where"),
    [
        ("setup:\n  motion_profile: bouncy", "setup/motion_profile"),
        ("setup:\n  resolution: 0x1080", "setup/resolution"),
        ("setup:\n  resolution: fullhd", "setup/resolution"),
        ("record:\n  enabled: true\n  fps: 0", "record/fps"),
        ("record:\n  enabled: true\n  fps: 240", "record/fps"),
        ("record:\n  enabled: true\n  output_name: ../bad.mkv", "record/output_name"),
        ("record:\n  enabled: true\n  extra: 1", "record"),
    ],
)
def test_schema_rejects_invalid_m4_extensions(patch: str, where: str) -> None:
    with pytest.raises(ScenarioError, match=where):
        parse(MINIMAL_BASE + patch + "\n")


# ------------------------------------------------------ Runner Integration --
def test_motion_profile_command_writes_shell_json_atomically(tmp_path: Path) -> None:
    xdg_cfg = tmp_path / "xdg_config"
    env = os.environ | {"XDG_CONFIG_HOME": str(xdg_cfg)}

    for profile, expected_reduced in [("reduced", True), ("expressive", False), ("performance", False)]:
        cmd = _motion_profile_command(profile)
        argv = shlex.split(cmd)
        proc = subprocess.run(argv, env=env, capture_output=True, text=True, check=False)
        assert proc.returncode == 0, proc.stderr

        cfg_path = xdg_cfg / "hornero" / "shell.json"
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
        assert data["appearance"]["motionProfile"] == profile
        assert data["appearance"]["reducedMotion"] is expected_reduced

    with pytest.raises(QAError, match="unsupported motion_profile"):
        _motion_profile_command("bouncy")


def test_resolution_sync_command_targets_compositor() -> None:
    hypr_cmd = _resolution_sync_command("hyprland", 1366, 768)
    assert "hyprctl eval" in hypr_cmd
    assert 'mode = "1366x768@60"' in hypr_cmd
    assert shlex.split(hypr_cmd)

    niri_cmd = _resolution_sync_command("niri", 1080, 1920)
    assert "niri msg --json outputs" in niri_cmd
    assert "niri msg output" in niri_cmd
    assert "1080x1920" in niri_cmd


def test_setup_syncs_resolution_and_motion_profile_on_booted_engine(tmp_path: Path) -> None:
    sc = parse(
        "id: smoke/sync\n"
        "purpose: Verify setup resolution and motion profile dispatch.\n"
        "requires: {compositor: hyprland, resolution: 1366x768}\n"
        "setup:\n"
        "  motion_profile: performance\n"
        "  resolution: 1366x768\n"
        "instruction: Sync resolution and motion profile.\n"
        "proof:\n"
        "  - probe: {run: 'true'}\n"
    )
    bundle = Bundle.create(tmp_path / "runs", "r-sync", {"scenario": sc.id}, sc.text)

    class _SyncEngine:
        compositor = "hyprland"

        def __init__(self) -> None:
            self.probes: list[str] = []
            self.synced = False

        def probe(self, command: str, timeout: float = 20.0) -> ProbeResult:
            self.probes.append(command)
            if "hyprctl eval" in command and "1366x768@60" in command:
                self.synced = True
            return ProbeResult(0, "ok", "")

        def screenshot(self, dest: Path, head: int = 0) -> Path:
            dest.parent.mkdir(parents=True, exist_ok=True)
            size = (1366, 768) if self.synced else (1280, 800)
            Image.effect_noise(size, 20).convert("RGB").save(dest)
            return dest

    eng = _SyncEngine()
    att = _Attempt(
        sc,
        cast(Any, eng),
        bundle,
        RunOptions(image=tmp_path / "img.qcow2"),
        frame_path=tmp_path / "work" / "frame.png",
    )
    att.setup()
    assert eng.synced is True
    assert any("1366x768@60" in cmd for cmd in eng.probes)
    assert any("motionProfile" in cmd and "performance" in cmd for cmd in eng.probes)


def test_run_once_defers_boot_resolution_check_until_setup_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sc = parse(
        "id: smoke/boot-res-sync\n"
        "purpose: Verify run_once syncs resolution in setup before asserting dimensions.\n"
        "requires: {compositor: hyprland, resolution: 1920x1080}\n"
        "instruction: Boot at 1280x800 and switch to 1920x1080 in setup.\n"
        "proof:\n"
        "  - screenshot: final\n"
    )
    state = QAState(root=tmp_path / "state")
    img_path = tmp_path / "ready.qcow2"
    img_path.write_bytes(b"qcow2")

    class _MockNativeEngine:
        def __init__(
            self,
            _state: QAState,
            _image: Path,
            run_dir: Path,
            outputs: int = 1,
            resolution: tuple[int, int] = (1280, 800),
            **_kw: Any,
        ) -> None:
            self.run_dir = run_dir
            self.image = _image
            self.outputs = outputs
            self.resolution = resolution
            self.compositor = "hyprland"
            self.work = tmp_path / "work" / run_dir.name
            self.work.mkdir(parents=True, exist_ok=True)
            self._alive = False
            self._synced = False
            self.probed: list[str] = []

        def start(self) -> None:
            self._alive = True

        def alive(self) -> bool:
            return self._alive

        def stop(self) -> None:
            self._alive = False

        def wait_ssh(self, timeout: float = 120.0) -> bool:
            return True

        def serial_text(self) -> str:
            return "HORNERO-SHELL-READY uptime=5.0\n"

        def collect_logs(self) -> None:
            pass

        def screenshot(self, dest: Path, head: int = 0) -> Path:
            dest.parent.mkdir(parents=True, exist_ok=True)
            # Before setup syncs, virtio-vga starts at 1280x800; after setup, 1920x1080.
            size = (1920, 1080) if self._synced else (1280, 800)
            Image.effect_noise(size, 30).convert("RGB").save(dest)
            return dest

        def probe(self, command: str, timeout: float = 20.0) -> ProbeResult:
            self.probed.append(command)
            if "hyprctl eval" in command and "1920x1080@60" in command:
                self._synced = True
            if "signal theme" in command:
                return ProbeResult(0, "hornero-signal-night", "")
            return ProbeResult(0, "ok", "")

    import hornero_qa.runner as runner_mod

    monkeypatch.setattr(runner_mod, "NativeEngine", _MockNativeEngine)
    result = run_once(state, sc, RunOptions(image=img_path))
    assert result["verdict"] == "pass", result["reason"]


def test_recording_lifecycle_and_media_export(tmp_path: Path) -> None:
    sc = parse(
        "id: flows/rec-test\n"
        "purpose: Verify wf-recorder start, stop, provenance sidecar, and media export.\n"
        "instruction: Record a test flow.\n"
        "record:\n"
        "  enabled: true\n"
        "  profile: youtube-fhd\n"
        "  fps: 60\n"
        "  output_name: demo-flow.mkv\n"
        "proof:\n"
        "  - probe: {run: 'true'}\n"
    )
    bundle = Bundle.create(
        tmp_path / "runs",
        "20261130T040000Z-flows-rec-test-1",
        {"scenario": sc.id, "product": {"shell_sha": "66b4c78"}},
        sc.text,
    )
    fake_video = b"\x1a\x45\xdf\xa3" + b"matroska-test-payload" * 32

    class _RecEngine:
        compositor = "hyprland"

        def __init__(self) -> None:
            self.probes: list[str] = []
            self.fetched: list[tuple[str, Path]] = []

        def probe(self, command: str, timeout: float = 20.0) -> ProbeResult:
            self.probes.append(command)
            return ProbeResult(0, "", "")

        def fetch_file(self, remote: str, dest: Path) -> Path:
            self.fetched.append((remote, dest))
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(fake_video)
            return dest

    eng = _RecEngine()
    att = _Attempt(
        sc,
        cast(Any, eng),
        bundle,
        RunOptions(image=tmp_path / "img.qcow2"),
        frame_path=tmp_path / "work" / "frame.png",
    )
    rec_state = att.start_recording()
    assert rec_state is not None
    assert any("wf-recorder -r 60 -f" in p for p in eng.probes)

    local_rec = att.stop_recording(rec_state)
    assert local_rec is not None and local_rec.is_file()
    assert local_rec.name == "demo-flow.mkv"
    sidecar = json.loads(local_rec.with_suffix(".json").read_text(encoding="utf-8"))
    assert sidecar["schema"] == "hornero.qa.recording/1"
    assert sidecar["sha256"] == hashlib.sha256(fake_video).hexdigest()
    assert sidecar["profile"] == "youtube-fhd"
    assert sidecar["fps"] == 60

    bundle.finish({"verdict": "pass", "class": None})
    loaded = load_bundle(bundle.root)
    assert loaded["recordings"] == ["demo-flow.mkv"]

    manifest = export_media([bundle.root], tmp_path / "media-out")
    assert manifest["recordings"][0]["file"] == "flows/rec-test/demo-flow.mkv"
    assert (tmp_path / "media-out" / "flows" / "rec-test" / "demo-flow.mkv").read_bytes() == fake_video

    # Tampered recording must be rejected by media.export()
    local_rec.write_bytes(fake_video + b"tamper")
    with pytest.raises(MediaError, match="sha256"):
        export_media([bundle.root], tmp_path / "media-out-bad")


def test_recording_start_failure_raises_harness_error(tmp_path: Path) -> None:
    sc = parse(MINIMAL_BASE + "record:\n  enabled: true\n  profile: youtube-fhd\n  fps: 60\n")
    bundle = Bundle.create(tmp_path / "runs", "r-rec-fail", {"scenario": sc.id}, sc.text)

    class _NoRecorderEngine:
        compositor = "hyprland"

        def probe(self, command: str, timeout: float = 20.0) -> ProbeResult:
            return ProbeResult(1, "", "wf-recorder not found")

    att = _Attempt(
        sc,
        cast(Any, _NoRecorderEngine()),
        bundle,
        RunOptions(image=tmp_path / "img.qcow2"),
        frame_path=tmp_path / "work" / "frame.png",
    )
    with pytest.raises(QAError, match="wf-recorder") as exc:
        att.start_recording()
    assert exc.value.cls is FailureClass.HARNESS


def test_recording_multi_output_targets_primary_output(tmp_path: Path) -> None:
    sc = parse(
        "id: flows/rec-multimon\n"
        "purpose: Verify multi-output recording passes -o so wf-recorder never blocks on prompt.\n"
        "requires: {compositor: hyprland, outputs: 2, resolution: 1920x1080}\n"
        "instruction: Record primary output on multi-monitor run.\n"
        "record:\n  enabled: true\n  profile: youtube-fhd\n  fps: 60\n"
        "proof:\n  - probe: {run: 'true'}\n"
    )
    bundle = Bundle.create(tmp_path / "runs", "r-rec-multi", {"scenario": sc.id}, sc.text)

    class _MultiRecEngine:
        compositor = "hyprland"

        def __init__(self) -> None:
            self.probes: list[str] = []

        def probe(self, command: str, timeout: float = 20.0) -> ProbeResult:
            self.probes.append(command)
            return ProbeResult(0, "", "")

    eng = _MultiRecEngine()
    att = _Attempt(
        sc,
        cast(Any, eng),
        bundle,
        RunOptions(image=tmp_path / "img.qcow2"),
        frame_path=tmp_path / "work" / "frame.png",
    )
    att.start_recording()
    assert any('wf-recorder -o "$out" -r 60 -f' in p for p in eng.probes)
    assert any("hyprctl monitors -j" in p for p in eng.probes)


# -------------------------------------------- 20 Flows & Matrix Coverage --
@pytest.mark.parametrize("scenario_id", CANONICAL_20_FLOWS + MATRIX_EXPANSION_IDS)
def test_m4_scenarios_validate_and_have_valid_shell_syntax(scenario_id: str) -> None:
    sc = load(SCENARIOS_DIR / f"{scenario_id}.yaml")
    assert sc.id == scenario_id
    assert sc.requires.get("engine", "native") == "native"
    assert sc.requires.get("compositor") in ("hyprland", "niri")
    assert sc.proof

    cmds = list(sc.setup.get("commands") or []) + [
        str(item["probe"]["run"]) for item in sc.steps + sc.proof if "probe" in item
    ]
    assert cmds, f"{scenario_id} must include probe/setup commands"
    for cmd in cmds:
        checked = subprocess.run(["bash", "-n"], input=cmd, text=True, capture_output=True, check=False)
        assert checked.returncode == 0, f"shell syntax error in {scenario_id}: {cmd!r}: {checked.stderr}"

    if scenario_id.startswith("flows/"):
        assert sc.record_enabled is True, f"{scenario_id} must enable recording for M6 showcase"
        assert sc.record.get("profile") == "youtube-fhd"
        assert sc.record.get("fps") == 60
        assert sc.record.get("output_name") == f"{Path(scenario_id).name}.mkv"


def test_all_16_bar_presets_are_covered_by_scenarios() -> None:
    layouts_seen: set[str] = set()
    for path in (SCENARIOS_DIR / "layouts").glob("*.yaml"):
        sc = load(path)
        if "layout" in sc.setup:
            layouts_seen.add(str(sc.setup["layout"]))
    for preset in ALL_16_BAR_PRESETS:
        assert preset in layouts_seen, f"missing bar preset coverage in scenarios/layouts/: {preset}"


def test_required_themes_resolutions_compositors_and_contrast_probes_present() -> None:
    all_scenarios = [load(p) for p in sorted(SCENARIOS_DIR.rglob("*.yaml"))]
    themes_seen = {str(sc.setup["theme"]) for sc in all_scenarios if "theme" in sc.setup}
    all_text = "\n".join(sc.text for sc in all_scenarios)
    for req_theme in ("hornero-signal-night", "hornero-signal-day", "hornero-signal-contrast"):
        assert req_theme in themes_seen
    for req_theme in (
        "hornero-signal-night",
        "hornero-signal-day",
        "hornero-signal-alabaster",
        "hornero-signal-contrast",
        "horneroctl appearance chromatic apply",
    ):
        assert req_theme in all_text

    resolutions_seen = {f"{sc.resolution[0]}x{sc.resolution[1]}" for sc in all_scenarios}
    for req_res in ("1366x768", "1920x1080", "3840x2160", "3440x1440", "1080x1920"):
        assert req_res in resolutions_seen

    niri_scenarios = [sc for sc in all_scenarios if sc.requires.get("compositor") == "niri"]
    assert len(niri_scenarios) >= 4
    assert any(sc.outputs >= 2 for sc in niri_scenarios)

    contrast_count = sum(
        len(sc.contrast_probes) + sum(1 for item in sc.steps + sc.proof if "contrast_probe" in item)
        for sc in all_scenarios
    )
    assert contrast_count >= 5

    motion_sc = load(SCENARIOS_DIR / "motion" / "profiles-matrix.yaml")
    for prof in ("expressive", "balanced", "performance", "reduced"):
        assert prof in motion_sc.text


def test_m4_triage_does_not_claim_unearned_pass() -> None:
    triage = yaml.safe_load(TRIAGE_PATH.read_text(encoding="utf-8"))
    entries = triage["scenarios"]
    for sid in CANONICAL_20_FLOWS + MATRIX_EXPANSION_IDS:
        assert sid in entries, f"missing triage entry for {sid}"
        entry = entries[sid]
        assert entry["decision"] == "fix"
        assert "NOT RUN" in entry["rationale"]
        assert "no PASS is claimed" in entry["rationale"]


def test_cli_validate_and_list_include_m4_scenarios(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["list"]) == 0
    out = capsys.readouterr().out
    for sid in CANONICAL_20_FLOWS + MATRIX_EXPANSION_IDS:
        assert sid in out


# ------------------------------------------------- Gate 1 Challenger Fixes --
def test_challenger_no_invalid_lock_unlock_or_theme_key() -> None:
    """Gate 1 (teamwork_challenger_m4_1): no scenario may call the nonexistent
    `lock unlock` IPC (unlock is PAM-only, shell#257) or select the nonexistent
    `.data.theme` field from `horneroctl appearance theme get` (it is `.data.id`)."""
    for path in sorted(SCENARIOS_DIR.rglob("*.yaml")):
        text = path.read_text(encoding="utf-8")
        assert "lock unlock" not in text, f"{path}: invalid IPC unlock"
        assert ".data.theme" not in text, f"{path}: theme id field is .data.id"


def test_challenger_flow16_exercises_osd_and_pam_unlock() -> None:
    sc = load(SCENARIOS_DIR / "flows" / "flow-16-notifications-osd-and-lock.yaml")
    assert "wpctl set-volume" in sc.text, "flow-16 must trigger the volume OSD"
    assert "brightness set" in sc.text, "flow-16 must trigger the brightness OSD"
    assert any(item.get("type") == "hornero" for item in sc.steps), "unlock must type the PAM password"
    assert "isDndEnabled" in sc.text, "DND state must be asserted live, not toggled blind"


def test_challenger_flows_have_no_error_masking_proofs() -> None:
    """Proofs must not pass on failure via `|| true; test -s/-f <file>` patterns."""
    for sid in CANONICAL_20_FLOWS:
        sc = load(SCENARIOS_DIR / f"{sid}.yaml")
        for item in sc.proof:
            run = str(item.get("probe", {}).get("run", ""))
            assert "|| true; test" not in run, f"{sid}: error-masking proof: {run!r}"
            assert ".config/quickshell/modules" not in run, f"{sid}: static source grep proof: {run!r}"
            assert ".config/quickshell/components" not in run, f"{sid}: static source grep proof: {run!r}"
            assert ".config/quickshell/services" not in run, f"{sid}: static source grep proof: {run!r}"
            assert ".config/quickshell/plugin" not in run, f"{sid}: static source grep proof: {run!r}"
            assert ".config/quickshell/assets" not in run, f"{sid}: static file proof: {run!r}"
            assert ".config/quickshell/config" not in run, f"{sid}: static config grep proof: {run!r}"


def test_challenger_flow11_writes_calendar_at_watched_path() -> None:
    sc = load(SCENARIOS_DIR / "flows" / "flow-11-temporal-orbital-clock-calendar.yaml")
    setup = "\n".join(str(c) for c in sc.setup.get("commands") or [])
    assert "local.ics" in setup, "CalendarEvents.localIcsPath is calendar/local.ics"
    assert "qa-agenda.ics" not in sc.text


def test_challenger_contrast_probes_sample_ink_vs_panel_not_wallpaper() -> None:
    for sid in (
        "flows/flow-02-bar-presets-popouts",
        "flows/flow-06-themes-chromatic-light-dark",
        "flows/flow-20-compositor-parity-niri-a11y",
        "themes/signal-alabaster-and-chromatic",
    ):
        sc = load(SCENARIOS_DIR / f"{sid}.yaml")
        probes = [i["contrast_probe"] for i in sc.steps + sc.proof if "contrast_probe" in i]
        assert probes, sid
        for probe in probes:
            bg = probe["bg"]
            assert not (bg["x"] == 0.5 and bg["y"] == 0.5), f"{sid}: bg samples wallpaper center"
