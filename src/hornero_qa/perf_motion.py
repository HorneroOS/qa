"""M3 perf/motion harness: deterministic, honest performance evidence.

Two lanes share one report schema (``hornero.qa.perf-motion/1``):

* Guest lane (native engine, inside the fixed QA VM): scenario probes under
  ``scenarios/perf/motion-*.yaml`` time real IPC transitions, sample the
  guest ``qs`` process and save JSON proof. Host-side, this module analyses
  the captured screenshot series for flicker.
* Host-offscreen lane: :func:`run_offscreen` launches the shell checkout's
  Quickshell config with ``QT_QPA_PLATFORM=offscreen`` in an isolated
  HOME/XDG tree, samples only the child process it spawned, and records
  exactly what happened. Offscreen Qt has no real GPU, no compositor
  frame clock and no 120 Hz output: frame-time, GPU and refresh-rate
  claims are therefore never made from this lane (see LIMITATIONS).

Nothing here contacts the operator's live session: the offscreen lane
spawns its own ``qs`` child with its own config tree and kills only that
child; the guest lane runs inside the QA VM.
"""

from __future__ import annotations

import json
import math
import os
import signal
import subprocess
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

SCHEMA = "hornero.qa.perf-motion/1"

STALL_FRAME_DIFF_THRESHOLD = 0.05
STALL_MIN_RUN = 3
TRANSITION_TOTAL_DELTA_MIN = 1.0
SETTLE_ENDPOINT_DISTANCE_MIN = 0.25
NON_MONOTONIC_MOTION_MARGIN = 0.05
NON_MONOTONIC_SETTLED_MARGIN = 0.25


class PerfMotionError(RuntimeError):
    """Explicit failure raised when perf-motion analysis cannot execute."""


LIMITATIONS = [
    "offscreen lane: no real GPU/compositor frame clock; GPU frame-time and 120 Hz claims are manual-only",
    "offscreen lane: Qt offscreen windows cannot be grabbed; intermediate frames come from the guest lane",
    "host numbers are labelled environment=offscreen/no-hardware and are never presented as hardware results",
]

DEFAULT_CACHE = Path.home() / ".cache" / "hornero-qa-perf"


@dataclass(frozen=True)
class ProcSample:
    at_ms: float
    utime_ticks: int
    stime_ticks: int
    rss_kb: int


@dataclass(frozen=True)
class PerfBudgets:
    max_rss_kb: int = 524288
    max_idle_cpu_percent: float = 10.0
    max_transition_p95_ms: float = 1500.0
    max_flicker_events: int = 0


def read_proc_sample(pid: int, at_ms: float | None = None) -> ProcSample:
    stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    # comm may contain spaces/parens; fields after the final ')' are stable.
    tail = stat.rsplit(")", 1)[1].split()
    utime, stime = int(tail[11]), int(tail[12])
    rss_kb = 0
    for line in Path(f"/proc/{pid}/status").read_text(encoding="utf-8").splitlines():
        if line.startswith("VmRSS:"):
            rss_kb = int(line.split()[1])
            break
    return ProcSample(
        at_ms=time.monotonic() * 1000 if at_ms is None else at_ms,
        utime_ticks=utime,
        stime_ticks=stime,
        rss_kb=rss_kb,
    )


def cpu_percent_between(first: ProcSample, last: ProcSample, clk_tck: int = 100) -> float:
    wall_s = (last.at_ms - first.at_ms) / 1000.0
    if wall_s <= 0:
        return 0.0
    ticks = (last.utime_ticks + last.stime_ticks) - (first.utime_ticks + first.stime_ticks)
    return round(100.0 * (ticks / clk_tck) / wall_s, 3)


def sample_process(pid: int, seconds: float, interval: float = 0.25) -> dict[str, Any]:
    samples: list[ProcSample] = []
    deadline = time.monotonic() + seconds
    while True:
        try:
            samples.append(read_proc_sample(pid))
        except (FileNotFoundError, ProcessLookupError):
            break
        if time.monotonic() >= deadline:
            break
        time.sleep(interval)
    if not samples:
        return {"pid": pid, "samples": 0, "rss_kb": 0, "cpu_percent": 0.0, "alive": False}
    cpu = cpu_percent_between(samples[0], samples[-1]) if len(samples) > 1 else 0.0
    return {
        "pid": pid,
        "samples": len(samples),
        "rss_kb": max(s.rss_kb for s in samples),
        "rss_last_kb": next((s.rss_kb for s in reversed(samples) if s.rss_kb > 0), 0),
        "cpu_percent": cpu,
        "alive": True,
    }


def percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = min(len(ordered) - 1, max(0, round((pct / 100.0) * (len(ordered) - 1))))
    return round(ordered[rank], 3)


def summarize_durations(samples_ms: list[float]) -> dict[str, float]:
    return {
        "count": float(len(samples_ms)),
        "min_ms": round(min(samples_ms), 3) if samples_ms else 0.0,
        "p50_ms": percentile(samples_ms, 50),
        "p95_ms": percentile(samples_ms, 95),
        "max_ms": round(max(samples_ms), 3) if samples_ms else 0.0,
    }


def _frame_array(path: Path) -> np.ndarray:
    with Image.open(path) as img:
        return np.asarray(img.convert("L"), dtype=np.float64)


def _frame_index(path: Path) -> tuple[int, int, str]:
    """Sort ``frame-NNNN.png`` numerically across the 9999 -> 10000 boundary."""
    suffix = path.stem.rsplit("-", 1)[-1]
    if suffix.isdigit():
        return (0, int(suffix), path.name)
    return (1, 0, path.name)


def analyze_frames(frame_paths: list[Path]) -> dict[str, Any]:
    """Anti-flicker analysis over an ordered intermediate-frame series.

    Processes frames in a bounded-memory streaming pass (keeping at most the
    first, last, previous, and current frame arrays in memory) so long video
    recordings do not exhaust host RAM.

    Flicker events (all deterministic, documented thresholds):
    - ``blank-mid-transition``: mean luminance < 2.0 or > 253.0 strictly inside the series.
    - ``stalled``: a run of >= 3 near-identical frames (diff < 0.05) strictly
      mid-transition (endpoint delta > 1.0 and frozen frame distance to both
      ``frames[0]`` and ``frames[-1]`` is > 0.25), ignoring lead-in and settled tails.
    - ``non-monotonic``: distance-to-final grows after having shrunk, using a
      0.05 margin during motion and a 0.25 margin once settled (<= 0.25 from final)
      so <= 0.15 luminance encoding/sensor noise on settled frames does not false-trigger.
    """
    n_frames = len(frame_paths)
    if n_frames == 0:
        return {
            "frames": 0,
            "mean_luminance": [],
            "mean_abs_diff": [],
            "settled_frame_index": None,
            "flicker_events": [],
            "flicker_count": 0,
        }

    first_frame = _frame_array(frame_paths[0])
    last_frame = first_frame if n_frames == 1 else _frame_array(frame_paths[-1])
    total_delta = float(np.abs(last_frame - first_frame).mean())

    diffs: list[float] = []
    means: list[float] = []
    dist_end: list[float] = []
    blank_events: list[dict[str, Any]] = []
    stall_events: list[dict[str, Any]] = []
    non_monotonic_events: list[dict[str, Any]] = []

    prev_frame: np.ndarray | None = None
    stall = 1
    for i, path in enumerate(frame_paths):
        if i == 0:
            frame = first_frame
        elif i == n_frames - 1:
            frame = last_frame
        else:
            frame = _frame_array(path)

        mean_lum = round(float(frame.mean()), 3)
        means.append(mean_lum)
        dist_end_i = (
            0.0
            if i == n_frames - 1
            else (total_delta if i == 0 else float(np.abs(frame - last_frame).mean()))
        )
        dist_end.append(dist_end_i)

        if prev_frame is not None:
            diff = round(float(np.abs(frame - prev_frame).mean()), 4)
            diffs.append(diff)
            if n_frames >= 3:
                stall = stall + 1 if diff < STALL_FRAME_DIFF_THRESHOLD else 1
                dist_start_i = float(np.abs(frame - first_frame).mean())
                if (
                    stall >= STALL_MIN_RUN
                    and total_delta > TRANSITION_TOTAL_DELTA_MIN
                    and dist_start_i > SETTLE_ENDPOINT_DISTANCE_MIN
                    and dist_end_i > SETTLE_ENDPOINT_DISTANCE_MIN
                ):
                    stall_events.append({"kind": "stalled", "frame": i, "run": stall})
                    stall = 1

        if n_frames >= 3 and 0 < i < n_frames - 1 and (mean_lum < 2.0 or mean_lum > 253.0):
            blank_events.append({"kind": "blank-mid-transition", "frame": i, "mean": mean_lum})

        prev_frame = frame

    settled_idx = n_frames - 1
    while settled_idx > 0 and dist_end[settled_idx - 1] <= SETTLE_ENDPOINT_DISTANCE_MIN:
        settled_idx -= 1

    if n_frames >= 3:
        for i in range(2, n_frames):
            margin = (
                NON_MONOTONIC_SETTLED_MARGIN
                if dist_end[i - 1] <= SETTLE_ENDPOINT_DISTANCE_MIN
                else NON_MONOTONIC_MOTION_MARGIN
            )
            if dist_end[i] > dist_end[i - 1] + margin and dist_end[i - 1] < dist_end[i - 2]:
                non_monotonic_events.append(
                    {"kind": "non-monotonic", "frame": i, "dist_to_final": round(dist_end[i], 4)}
                )

    events = blank_events + stall_events + non_monotonic_events
    return {
        "frames": n_frames,
        "mean_luminance": means,
        "mean_abs_diff": diffs,
        "settled_frame_index": settled_idx,
        "flicker_events": events,
        "flicker_count": len(events),
    }


def analyze_video(video_path: Path, fps: float = 15.0, work_dir: Path | None = None) -> dict[str, Any]:
    """Extract PNG frames from ``video_path`` with ffmpeg and run :func:`analyze_frames`."""
    if not math.isfinite(fps) or fps <= 0:
        raise ValueError(f"fps must be a positive finite number, got {fps!r}")
    if not video_path.is_file():
        raise PerfMotionError(f"video file not found: {video_path}")

    def _extract_and_analyze(frames_dir: Path) -> dict[str, Any]:
        frames_dir.mkdir(parents=True, exist_ok=True)
        for stale in frames_dir.glob("frame-*.png"):
            stale.unlink()
        pattern = frames_dir / "frame-%04d.png"
        cmd = [
            "ffmpeg",
            "-v",
            "error",
            "-threads",
            "2",
            "-filter_threads",
            "2",
            "-i",
            str(video_path),
            "-vf",
            f"fps={fps}",
            "-threads",
            "2",
            str(pattern),
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        except FileNotFoundError as exc:
            raise PerfMotionError(
                "ffmpeg is not installed or not on PATH; cannot extract video frames"
            ) from exc
        if proc.returncode != 0:
            detail = proc.stderr.strip() or f"exit code {proc.returncode}"
            raise PerfMotionError(f"ffmpeg failed extracting frames from {video_path}: {detail}")
        frames = sorted(frames_dir.glob("frame-*.png"), key=_frame_index)
        if len(frames) < 2:
            raise PerfMotionError(f"need >=2 extracted PNG frames from {video_path}, got {len(frames)}")
        return {**analyze_frames(frames), "video_path": str(video_path), "fps": fps}

    if work_dir is not None:
        return _extract_and_analyze(work_dir)
    with tempfile.TemporaryDirectory(prefix="hornero-qa-video-") as tmp:
        return _extract_and_analyze(Path(tmp))


def evaluate(report: dict[str, Any], budgets: PerfBudgets) -> dict[str, Any]:
    failures: list[str] = []
    proc = report.get("process", {})
    if proc.get("rss_kb", 0) > budgets.max_rss_kb:
        failures.append(f"rss_kb {proc.get('rss_kb')} > {budgets.max_rss_kb}")
    if proc.get("cpu_percent", 0.0) > budgets.max_idle_cpu_percent:
        failures.append(f"cpu_percent {proc.get('cpu_percent')} > {budgets.max_idle_cpu_percent}")
    trans = report.get("transitions", {})
    if trans.get("p95_ms", 0.0) > budgets.max_transition_p95_ms:
        failures.append(f"transition p95 {trans.get('p95_ms')} > {budgets.max_transition_p95_ms}")
    flicker = report.get("frames_analysis", {})
    if flicker.get("flicker_count", 0) > budgets.max_flicker_events:
        failures.append(f"flicker {flicker.get('flicker_count')} > {budgets.max_flicker_events}")
    return {"verdict": "fail" if failures else "pass", "failures": failures, "budgets": asdict(budgets)}


@dataclass
class OffscreenResult:
    report: dict[str, Any] = field(default_factory=dict)


def run_offscreen(shell_qml: Path, out_dir: Path, seconds: float = 8.0) -> dict[str, Any]:
    """Launch qs offscreen (isolated env), sample our own child, report honestly."""
    out_dir.mkdir(parents=True, exist_ok=True)
    home = out_dir / "home"
    (home / ".config").mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env.update(
        {
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(home / ".config"),
            "XDG_CACHE_HOME": str(out_dir / "cache"),
            "XDG_RUNTIME_DIR": str(out_dir / "runtime"),
            "QT_QPA_PLATFORM": "offscreen",
            "HORNERO_QA_PERF_OFFSCREEN": "1",
        }
    )
    Path(env["XDG_RUNTIME_DIR"]).mkdir(parents=True, exist_ok=True)
    log_path = out_dir / "qs-offscreen.log"
    started = time.monotonic()
    try:
        proc_check = subprocess.run(["qs", "--version"], capture_output=True, timeout=5, check=False)
        qs_version = proc_check.stdout.decode(errors="replace").strip()
    except (FileNotFoundError, subprocess.TimeoutExpired):
        qs_version = ""
    if not qs_version:
        report: dict[str, Any] = {
            "schema": SCHEMA,
            "lane": "host-offscreen",
            "environment": "offscreen/no-hardware",
            "limitations": LIMITATIONS,
            "shell_qml": str(shell_qml),
            "wall_ms": 0.0,
            "qs_exit_code": None,
            "qs_alive_after_sampling": False,
            "process": {"pid": 0, "samples": 0, "rss_kb": 0, "cpu_percent": 0.0, "alive": False},
            "transitions": {},
            "frames_analysis": {"frames": 0, "flicker_count": 0, "note": "qs binary not available"},
            "qs_log_tail": "qs binary not found on PATH; offscreen lane inconclusive on this host",
            "verdict": "inconclusive",
        }
        (out_dir / "perf-motion-report.json").write_text(
            json.dumps(report, indent=2) + "\n", encoding="utf-8"
        )
        return report
    with log_path.open("wb") as log:
        proc = subprocess.Popen(
            ["qs", "-p", str(shell_qml), "--no-duplicate"],
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        try:
            proc_info = sample_process(proc.pid, seconds=min(seconds, 8.0), interval=0.25)
            alive_after_sampling = proc.poll() is None
        finally:
            if proc.poll() is None:
                proc.send_signal(signal.SIGTERM)
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
    wall_ms = round((time.monotonic() - started) * 1000, 1)
    log_tail = log_path.read_text(encoding="utf-8", errors="replace")[-2000:]
    report = {
        "schema": SCHEMA,
        "lane": "host-offscreen",
        "environment": "offscreen/no-hardware",
        "limitations": LIMITATIONS,
        "shell_qml": str(shell_qml),
        "wall_ms": wall_ms,
        "qs_exit_code": proc.returncode,
        "qs_alive_after_sampling": alive_after_sampling,
        "process": proc_info,
        "transitions": {},
        "frames_analysis": {
            "frames": 0,
            "flicker_count": 0,
            "note": "offscreen Qt cannot grab windows; frames are guest-lane only",
        },
        "qs_log_tail": log_tail,
    }
    # A qs that exited immediately is inconclusive, never a fabricated pass.
    report["verdict"] = "inconclusive" if not alive_after_sampling else "measured"
    (out_dir / "perf-motion-report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report
