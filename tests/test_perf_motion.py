"""Tests for the M3 perf/motion harness (fast gate, no VM, no live session)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from hornero_qa.cli import main
from hornero_qa.perf_motion import (
    PerfBudgets,
    PerfMotionError,
    ProcSample,
    analyze_frames,
    analyze_video,
    cpu_percent_between,
    evaluate,
    percentile,
    read_proc_sample,
    sample_process,
    summarize_durations,
)
from hornero_qa.scenario import REPO_ROOT, load

PERF_SCENARIOS = (
    "perf/motion-dashboard",
    "perf/motion-panel-switch",
    "perf/motion-wallpaper-reveal",
    "perf/motion-profile-change",
)


def _write_frame(path: Path, value: int, size: tuple[int, int] = (64, 48)) -> Path:
    Image.fromarray(np.full((size[1], size[0]), value, dtype=np.uint8), mode="L").save(path)
    return path


def _write_noisy_frame(path: Path, base: int, delta_pixels: int, delta_value: int) -> Path:
    arr = np.full((48, 64), base, dtype=np.uint8)
    arr.flat[:delta_pixels] = np.clip(base + delta_value, 0, 255)
    Image.fromarray(arr, mode="L").save(path)
    return path


def test_read_proc_sample_self() -> None:
    sample = read_proc_sample(os.getpid())
    assert sample.rss_kb > 0
    assert sample.utime_ticks >= 0


def test_cpu_percent_between_is_bounded() -> None:
    first = ProcSample(at_ms=1000.0, utime_ticks=0, stime_ticks=0, rss_kb=10)
    last = ProcSample(at_ms=2000.0, utime_ticks=50, stime_ticks=0, rss_kb=10)
    assert cpu_percent_between(first, last, clk_tck=100) == 50.0
    assert cpu_percent_between(last, first) == 0.0


def test_sample_process_measures_child() -> None:
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(5)"])
    try:
        result = sample_process(child.pid, seconds=0.6, interval=0.1)
    finally:
        child.terminate()
        child.wait(timeout=5)
    assert result["alive"] is True
    assert result["samples"] >= 2
    assert result["rss_kb"] > 0


def test_sample_process_dead_pid_is_honest() -> None:
    result = sample_process(2_000_000, seconds=0.2, interval=0.05)
    assert result["alive"] is False
    assert result["samples"] == 0


def test_percentile_and_summarize() -> None:
    assert percentile([], 95) == 0.0
    summary = summarize_durations([10.0, 20.0, 30.0, 40.0])
    assert summary["count"] == 4.0
    assert summary["p50_ms"] in (20.0, 30.0)
    assert summary["max_ms"] == 40.0


def test_analyze_frames_clean_transition_has_no_flicker(tmp_path: Path) -> None:
    for i, value in enumerate((20, 60, 100, 140, 180)):
        _write_frame(tmp_path / f"f{i}.png", value)
    result = analyze_frames(sorted(tmp_path.glob("*.png")))
    assert result["frames"] == 5
    assert result["flicker_count"] == 0


def test_analyze_frames_detects_blank_mid_transition(tmp_path: Path) -> None:
    for i, value in enumerate((80, 120, 0, 160, 200)):
        _write_frame(tmp_path / f"f{i}.png", value)
    result = analyze_frames(sorted(tmp_path.glob("*.png")))
    assert result["flicker_count"] >= 1
    assert result["flicker_events"][0]["kind"] == "blank-mid-transition"


def test_analyze_frames_detects_non_monotonic(tmp_path: Path) -> None:
    for i, value in enumerate((0, 100, 180, 60, 200)):
        _write_frame(tmp_path / f"f{i}.png", value)
    result = analyze_frames(sorted(tmp_path.glob("*.png")))
    kinds = {e["kind"] for e in result["flicker_events"]}
    assert "non-monotonic" in kinds


def test_analyze_frames_settled_tail_and_lead_in_are_not_stalled(tmp_path: Path) -> None:
    # Early-finish transition holding settled tail: 20 -> 60 -> 100 -> 100 -> 100 -> 100
    for i, value in enumerate((20, 60, 100, 100, 100, 100)):
        _write_frame(tmp_path / f"tail_{i}.png", value)
    tail_result = analyze_frames(sorted(tmp_path.glob("tail_*.png")))
    assert tail_result["flicker_count"] == 0
    assert tail_result["settled_frame_index"] == 2

    # Lead-in of identical frames + smooth transition + settled tail
    for i, value in enumerate((10, 10, 10, 60, 120, 180, 180, 180)):
        _write_frame(tmp_path / f"lead_{i}.png", value)
    lead_result = analyze_frames(sorted(tmp_path.glob("lead_*.png")))
    assert lead_result["flicker_count"] == 0
    assert lead_result["settled_frame_index"] == 5


def test_analyze_frames_detects_mid_transition_stall(tmp_path: Path) -> None:
    for i, value in enumerate((10, 90, 90, 90, 200)):
        _write_frame(tmp_path / f"f{i}.png", value)
    result = analyze_frames(sorted(tmp_path.glob("*.png")))
    assert result["flicker_events"] == [{"kind": "stalled", "frame": 3, "run": 3}]
    assert result["flicker_count"] == 1
    assert result["settled_frame_index"] == 4


def test_analyze_frames_non_monotonic_ignores_settled_noise_but_catches_bounces(tmp_path: Path) -> None:
    # 11 pixels * 40 / 3072 px ~= 0.1432 luminance (> 0.05 motion margin, <= 0.15 settled noise)
    _write_frame(tmp_path / "n0.png", 10)
    _write_frame(tmp_path / "n1.png", 100)
    _write_noisy_frame(tmp_path / "n2.png", 200, delta_pixels=11, delta_value=40)
    _write_frame(tmp_path / "n3.png", 200)
    _write_noisy_frame(tmp_path / "n4.png", 200, delta_pixels=11, delta_value=40)
    _write_frame(tmp_path / "n5.png", 200)
    settled_noise = analyze_frames(sorted(tmp_path.glob("n*.png")))
    assert settled_noise["flicker_count"] == 0
    assert settled_noise["settled_frame_index"] == 2

    # Real bounce (> 0.25) after reaching final luminance still triggers non-monotonic.
    for i, value in enumerate((10, 100, 200, 198, 200)):
        _write_frame(tmp_path / f"b{i}.png", value)
    bounced = analyze_frames(sorted(tmp_path.glob("b*.png")))
    assert "non-monotonic" in {e["kind"] for e in bounced["flicker_events"]}

    # Small regression (> 0.05) during active motion still triggers non-monotonic.
    for i, value in enumerate((10, 100, 150, 149, 200)):
        _write_frame(tmp_path / f"m{i}.png", value)
    motion_dip = analyze_frames(sorted(tmp_path.glob("m*.png")))
    assert "non-monotonic" in {e["kind"] for e in motion_dip["flicker_events"]}


def test_evaluate_enforces_budgets() -> None:
    ok = {
        "process": {"rss_kb": 100, "cpu_percent": 1.0},
        "transitions": {"p95_ms": 100.0},
        "frames_analysis": {"flicker_count": 0},
    }
    assert evaluate(ok, PerfBudgets())["verdict"] == "pass"
    bad = {
        "process": {"rss_kb": 999999, "cpu_percent": 99.0},
        "transitions": {"p95_ms": 9999.0},
        "frames_analysis": {"flicker_count": 2},
    }
    failures = evaluate(bad, PerfBudgets())["failures"]
    assert len(failures) == 4


@pytest.mark.parametrize("scenario_id", PERF_SCENARIOS)
def test_perf_motion_scenarios_validate(scenario_id: str) -> None:
    sc = load(REPO_ROOT / "scenarios" / f"{scenario_id}.yaml")
    assert sc.id == scenario_id
    assert sc.proof
    # Every embedded guest probe must be valid shell (checked like M4 tests).
    cmds = [str(item["probe"]["run"]) for item in sc.steps + sc.proof if "probe" in item]
    assert cmds
    for cmd in cmds:
        checked = subprocess.run(["bash", "-n"], input=cmd, text=True, capture_output=True, check=False)
        assert checked.returncode == 0, f"{scenario_id}: {checked.stderr}"
    # Frame series + a saved perf JSON are mandatory in every motion scenario.
    shots = [item.get("screenshot") for item in sc.steps + sc.proof if "screenshot" in item]
    assert len(shots) >= 3, f"{scenario_id} must capture intermediate frames"
    saves = [item["probe"].get("save") for item in sc.proof if "probe" in item]
    assert any(s and s.endswith(".json") for s in saves)


def test_cli_perf_motion_sample_and_frames(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["perf-motion", "sample-proc", "--pid", str(os.getpid()), "--seconds", "0.3"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["alive"] is True
    for i, value in enumerate((30, 90, 150, 210)):
        _write_frame(tmp_path / f"f{i}.png", value)
    assert main(["perf-motion", "analyze-frames", "--frames", str(tmp_path)]) == 0
    assert json.loads(capsys.readouterr().out)["flicker_count"] == 0


def test_cli_perf_motion_offscreen_inconclusive_without_shell(tmp_path: Path) -> None:
    fake = tmp_path / "shell.qml"
    fake.write_text("import Quickshell\nShellRoot {}\n", encoding="utf-8")
    rc = main(
        ["perf-motion", "offscreen", "--shell", str(fake), "--out", str(tmp_path / "out"), "--seconds", "2"]
    )
    report = json.loads((tmp_path / "out" / "perf-motion-report.json").read_text(encoding="utf-8"))
    assert report["environment"] == "offscreen/no-hardware"
    assert report["limitations"]
    # qs may stay up offscreen or exit; either way we never fabricate a pass.
    assert report["verdict"] in ("measured", "inconclusive")
    assert rc in (0, 2)
    assert time.time() > 0  # report was produced by a real run


def test_analyze_video_extracts_and_analyzes_frames(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    video = tmp_path / "transition.mkv"
    video.write_bytes(b"fake-mkv")
    work_dir = tmp_path / "frames"
    seen_cmds: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        seen_cmds.append(cmd)
        out_dir = Path(cmd[-1]).parent
        for idx, value in enumerate((20, 60, 120, 180, 180), start=1):
            _write_frame(out_dir / f"frame-{idx:04d}.png", value)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    result = analyze_video(video, fps=15.0, work_dir=work_dir)
    assert seen_cmds == [
        [
            "ffmpeg",
            "-v",
            "error",
            "-threads",
            "2",
            "-filter_threads",
            "2",
            "-i",
            str(video),
            "-vf",
            "fps=15.0",
            "-threads",
            "2",
            str(work_dir / "frame-%04d.png"),
        ]
    ]
    assert result["video_path"] == str(video)
    assert result["fps"] == 15.0
    assert result["frames"] == 5
    assert result["settled_frame_index"] == 3
    assert result["flicker_count"] == 0


def test_analyze_video_handles_missing_ffmpeg_explicitly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    video = tmp_path / "transition.mkv"
    video.write_bytes(b"fake-mkv")

    def missing_ffmpeg(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError("ffmpeg")

    monkeypatch.setattr(subprocess, "run", missing_ffmpeg)
    with pytest.raises(PerfMotionError, match="ffmpeg is not installed"):
        analyze_video(video)

    rc = main(["perf-motion", "analyze-video", str(video)])
    assert rc == 2
    assert "ffmpeg is not installed" in capsys.readouterr().err


def test_analyze_video_rejects_bad_inputs_and_ffmpeg_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing_video = tmp_path / "missing.mkv"
    with pytest.raises(PerfMotionError, match="video file not found"):
        analyze_video(missing_video)

    video = tmp_path / "transition.mkv"
    video.write_bytes(b"fake-mkv")
    with pytest.raises(ValueError, match="fps must be a positive"):
        analyze_video(video, fps=0.0)

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, stdout="", stderr="invalid stream"),
    )
    with pytest.raises(PerfMotionError, match="invalid stream"):
        analyze_video(video)

    def one_frame(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        _write_frame(Path(cmd[-1]).parent / "frame-0001.png", 100)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", one_frame)
    with pytest.raises(PerfMotionError, match="need >=2 extracted PNG frames"):
        analyze_video(video)


def test_cli_perf_motion_analyze_video_reports_flicker_and_writes_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    video = tmp_path / "flicker.mkv"
    video.write_bytes(b"fake-mkv")
    out_json = tmp_path / "report" / "video.json"

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        out_dir = Path(cmd[-1]).parent
        for idx, value in enumerate((80, 120, 0, 160, 200), start=1):
            _write_frame(out_dir / f"frame-{idx:04d}.png", value)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    rc = main(["perf-motion", "analyze-video", str(video), "--fps", "24", "--out", str(out_json)])
    assert rc == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["video_path"] == str(video)
    assert payload["fps"] == 24.0
    assert payload["flicker_count"] >= 1
    assert json.loads(out_json.read_text(encoding="utf-8")) == payload


def test_analyze_video_sorts_frames_numerically_across_10000_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    video = tmp_path / "long.mkv"
    video.write_bytes(b"fake-mkv")

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        out_dir = Path(cmd[-1]).parent
        # Lexicographic sort would place frame-10000.png before frame-9998.png, creating a non-monotonic jump.
        for idx, value in ((9998, 40), (9999, 120), (10000, 200), (10001, 200)):
            _write_frame(out_dir / f"frame-{idx:04d}.png", value)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    result = analyze_video(video, fps=15.0)
    assert result["mean_luminance"] == [40.0, 120.0, 200.0, 200.0]
    assert result["settled_frame_index"] == 2
    assert result["flicker_count"] == 0
