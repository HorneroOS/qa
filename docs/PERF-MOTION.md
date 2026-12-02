# M3 perf/motion harness

Reproducible performance and motion evidence for Living Desktop, without
depending on a human turning on a machine. Clean-room: this harness measures
the Hornero shell's own IPC, processes and frames; it copies no third-party
QML/JS/GLSL or assets.

## Lanes

| Lane | Where | What it honestly measures |
| --- | --- | --- |
| Guest (native engine) | Fixed QA VM (2 vCPU, 2 GiB, 1280x800) | IPC transition latency (open/close, panel switch, wallpaper reveal, profile change), guest `qs` CPU/RSS idle and after interactions, intermediate screenshots for anti-flicker review |
| Host-offscreen | Any host with `qs` | Offscreen launch of the shell checkout under test, CPU/RSS of the spawned child only, startup survival. Never presents numbers as hardware/GPU results |

## Exact commands

```sh
# Fast gate (CI, no VM): harness unit/contract tests
systemd-run --user --scope -p MemoryMax=2G -p MemorySwapMax=0 \
  uv run pytest tests/test_perf_motion.py -q

# Host-offscreen run against the shell checkout on main (isolated HOME/XDG)
uv run hornero-qa perf-motion offscreen \
  --shell ../shell/shell.qml \
  --out ~/.cache/hornero-qa-perf/run-$(date +%Y%m%dT%H%M%S)

# Sample any single PID (CPU/RSS from /proc)
uv run hornero-qa perf-motion sample-proc --pid <pid> --seconds 3

# Anti-flicker analysis of a captured frame series (guest bundle screenshots)
uv run hornero-qa perf-motion analyze-frames --frames <dir-with-ordered-pngs>

# Extract PNG frames from a recorded video via ffmpeg and analyze for flicker
uv run hornero-qa perf-motion analyze-video <video-path> --fps 15

# Guest lane (approved KVM window, ready image required)
uv run hornero-qa run perf/motion-dashboard
uv run hornero-qa run perf/motion-panel-switch
uv run hornero-qa run perf/motion-wallpaper-reveal
uv run hornero-qa run perf/motion-profile-change
```

## Artifacts

- Host-offscreen: `~/.cache/hornero-qa-perf/<run>/perf-motion-report.json`
  (schema `hornero.qa.perf-motion/1`) plus `qs-offscreen.log`. Nothing is
  written under `/tmp`.
- Guest: the normal evidence bundle under
  `~/.local/share/hornero/qa/runs/<run-id>`; each scenario saves
  `perf-motion-*.json` proof and always captures screenshots.

## Budgets (same ceilings as existing perf scenarios)

- `max_rss_kb: 524288`, idle `max_cpu_percent: 10`, transition
  `max_ipc_ms: 1500` (see `scenarios/perf/baseline.yaml` and
  `scenarios/perf/interaction-latency.yaml`). Anti-flicker: zero blank
  mid-transition, stalled or non-monotonic frames.

## Limits and the manual hardware step

Offscreen Qt has no real GPU, no compositor frame clock and no 120 Hz
output, and offscreen windows cannot be grabbed. GPU frame-time, real
refresh-rate behaviour and on-device flicker therefore remain a manual
step, with the same harness ready to run on pelicano/colibri after `yay`:

```sh
uv run hornero-qa perf-motion offscreen --shell ../shell/shell.qml
uv run hornero-qa run perf/motion-dashboard   # on the device, KVM lane
```

Reports from this machine are always labelled
`environment: offscreen/no-hardware`; guest reports state the fixed VM
shape. A `qs` that exits immediately offscreen is reported
`inconclusive` — the harness never fabricates a pass.

## Real run on this machine (offscreen/no-hardware)

Run 2026-12-01 against the shell checkout at `8a3491f` (read-only), artifact
`~/.cache/hornero-qa-perf/run-m3prep/perf-motion-report.json`:

- verdict: `inconclusive` (never relabelled as a pass)
- `qs` exit code 255: `No PanelWindow backend loaded` under
  `QT_QPA_PLATFORM=offscreen` (`StyledWindow` unavailable), so no
  transition, idle or frame numbers exist from this lane on this host
- process sampled during the failed load attempt only (33 samples, 8 s):
  max RSS 119940 KiB, 13.616 percent CPU — a load-attempt figure, not idle
- guest lane remains the source of transition/frame numbers; run the four
  `perf/motion-*` scenarios in the next approved KVM window or on
  pelicano/colibri after `yay` using the commands above
