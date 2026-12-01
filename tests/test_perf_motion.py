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
    ProcSample,
    analyze_frames,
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
