# Visual evidence (offscreen, reproducible)

Honest offscreen PNG package for the post-Wave-3/5 shell. **This is not
hardware, GPU, frame-time or 120 Hz evidence.** Every capture is labelled
`environment: offscreen/no-hardware` in
`docs/evidence/visual-offscreen-2026-12-01/visual-evidence.json`
(schema `hornero.qa.visual-evidence/1`).

## Tool

`hornero-qa visual-evidence run` reuses the shell checkout's own harness
read-only (`tests/render/build.sh`, `build-dash.sh`, `render.sh`,
`tests/qml/popouts/harness.qml`); it adds no new QML scenes and duplicates
no infrastructure from qa#115 (`perf-motion`) or shell#776 (e2e).

```sh
# shell-main = HorneroOS/shell at origin/main e5fb802 (read-only worktree)
systemd-run --user --scope -p MemoryMax=2G -p MemorySwapMax=0 \
  uv run hornero-qa visual-evidence run \
  --shell <shell-main> \
  --out docs/evidence/visual-offscreen-2026-12-01
# then remove the transient work/ scratch/ *.log from --out before committing
```

## Verified (offscreen, 1280x800, shell `e5fb802`)

| Scene | File | Result |
| --- | --- | --- |
| Workspace Plate (default `face: plate`) | `workspace-plate.png` | PASS, non-blank |
| Workspace Morph (`face: morph`, #782) + travel | `workspace-morph.png`, `workspace-morph-frames/frame-00..05.png` | PASS, 6 intermediate frames captured |
| Panel Light (`hornero-signal-day`) | `panel-light.png` | PASS, non-blank |
| Dashboard Dark (`hornero-signal-night`) | `dashboard-dark.png` | PASS, mean luminance 27.3 |
| Dashboard Light (`hornero-signal-day`) | `dashboard-light.png` | PASS, mean luminance 165.8 |
| Wi-Fi RadarOrbit popout (#779) | `network-radar.png` | PASS, `POPO` open report present, **zero RadarOrbit warnings**; 8 remaining warnings are environmental (Qt version, locale, unset compositor sockets, missing fixture state files) — not "zero warnings" overall |
| Wallpaper gallery / carousel / reveal | — | **INCONCLUSIVE — not rendered.** No offscreen wallpaper-gallery harness exists in shell (`tests/render` has bar/dashboard only; `WallpaperGalleryWindow` is a PanelWindow scene). No mockup is presented as a capture. Guest lane: `uv run hornero-qa run perf/motion-wallpaper-reveal` |

Dashboard renders also log a pre-existing `VinylDisc.qml Delegate must be
of Item type` warning (shell-owned, not RadarOrbit); recorded in the JSON,
not hidden.

## Not verified

Real frame times, GPU, refresh rate / 120 Hz, compositor behaviour,
on-device flicker, wallpaper reveal intermediate frames, and any live
Wayland session. Those need the manual step below; nothing here is
presented as measuring them.

## Manual hardware step (exact)

```sh
# On pelicano/colibri after installing the merged shell, in a live session:
uv run hornero-qa run perf/motion-wallpaper-reveal
uv run hornero-qa run perf/motion-dashboard
uv run hornero-qa perf-motion analyze-frames --frames <bundle-screenshots-dir>
```

Then compare the guest bundle screenshots frame by frame; only that run
can support frame/flicker claims, and only for the VM shape it states.
