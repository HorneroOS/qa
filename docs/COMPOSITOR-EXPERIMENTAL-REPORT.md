# Experimental Compositors Validation Report

Status: **Experimental / `NOT RUN` in live KVM sessions** (`QA #118` parity)

## 1. Public Support Boundary

HorneroOS publicly supports and guarantees **only two Wayland compositors**:

| Compositor | Public Status | Edition Catalogue (`hornero/editions/catalogue.yaml`) | QA Image Builder (`hornero_qa.image`) | Live KVM Baseline |
|---|---|---|---|---|
| **Hyprland** | **Supported (default)** | `maturity: supported` (`desktop.compositor.default: hyprland`) | Supported | Tracked passing runs |
| **Niri** | **Supported (capability-bounded)** | `maturity: supported` (`desktop.compositor.supported: [hyprland, niri]`) | Supported (`niri`, `xwayland-satellite`, GNOME/GTK portals) | Tracked single-output baseline (`compositors/niri-desktop-baseline`) |
| **Sway** | Experimental (`NOT RUN`) | Not listed in `editions.desktop.compositor.supported` | Unsupported (`SystemExit`) | **`NOT RUN`** (`Never executed`) |
| **Scroll** | Experimental (`NOT RUN`) | Not listed in `editions.desktop.compositor.supported` | Unsupported (`SystemExit`) | **`NOT RUN`** (`Never executed`) |
| **MangoWC** | Experimental (`NOT RUN`) | Not listed in `editions.desktop.compositor.supported` | Unsupported (`SystemExit`) | **`NOT RUN`** (`Never executed`) |
| **Miracle-WM** | Experimental (`NOT RUN`) | Not listed in `editions.desktop.compositor.supported` | Unsupported (`SystemExit`) | **`NOT RUN`** (`Never executed`) |
| **labwc** | Experimental / Planned (`NOT RUN`) | `maturity: planned`, `packageSet: null`, `capabilities: []` | Unsupported (`SystemExit`) | **`NOT RUN`** (`Never executed`) |

All five experimental Wayland session entries in `HorneroOS/config/desktop/wayland-sessions/` are explicitly labelled `(Experimental)` and gated behind `TryExec` so they stay hidden unless the user installs the compositor package manually.

---

## 2. Host Environment & Verification Scope

On the verification workstation (2026-12-02):

- Installed locally: `/usr/bin/hyprland` only.
- **Absent locally (`which` confirmed missing):** `niri`, `sway`, `scroll`, `mango`, `mangowc`, `miracle-wm`, `labwc`, `swaymsg`, `scrollmsg`, `mmsg`, `miraclemsg`.
- Local KVM ready-image runs for the five experimental compositors are gated (`HorneroOS/qa` `image.py` and `guest/qa-session.sh` only provision `hyprland` and `niri`).

Accordingly, **no live-session `PASS` is claimed** for Sway, Scroll, MangoWC, Miracle-WM, or labwc. All validation in this milestone is static, schema-based, contract-aligned across `qa`, `config`, `shell`, and `hornero`, and verified via unit/contract tests.

---

## 3. Per-Compositor Validation Summary

### 3.1 Summary Matrix

| Scenario ID | Compositor (`requires.compositor`) | Session Desktop (`config/desktop/wayland-sessions/`) | Shell Backend & Capabilities (`shell/services/compositor/`) | `horneroctl` Backend & Capabilities (`hornero_core/compositor.v`) | Portal Backend (`xdg-desktop-portal`) | Live KVM Status |
|---|---|---|---|---|---|---|
| `compositors/sway-desktop-baseline` | `sway` | `hornero-sway.desktop` (`Exec=sway`, `DesktopNames=sway;`) | `I3Backend` (`variant="sway"`): `workspaces`, `dpms`, `workspaceEvents`, `workspaceFocus`, `monitorPower` (`allWindowSummaries` empty) | `sway` (`ipc_binary: swaymsg`, `capabilities: detection`) | `sway-portals.conf` (`ScreenCast=wlr;`, `Screenshot=wlr;`) | **`NOT RUN`** |
| `compositors/scroll-desktop-baseline` | `scroll` | `hornero-scroll.desktop` (`Exec=scroll`, `DesktopNames=scroll;`) | `I3Backend` (`variant="scroll"`): `workspaces`, `dpms`, `workspaceEvents`, `workspaceFocus`, `monitorPower` (`allWindowSummaries` empty) | `scroll` (`ipc_binary: scrollmsg`, `capabilities: detection`) | `scroll-portals.conf` (`ScreenCast=wlr;`, `Screenshot=wlr;`) | **`NOT RUN`** |
| `compositors/mangowc-desktop-baseline` | `mangowc` | `hornero-mango.desktop` (`Exec=mango`, `DesktopNames=mango;`) | `MangoBackend` (`mmsg watch all-clients`/`all-monitors`): `tags`, `windowGeometry`, `workspaceEvents`, `windowEvents`; `workspaces: false`, `workspaceFocus: false` | `mango` (`ipc_binary: mmsg`, `capabilities: detection`) | `mango-portals.conf` (`ScreenCast=wlr;`, `Screenshot=wlr;`) | **`NOT RUN`** |
| `compositors/miraclewm-desktop-baseline` | `miraclewm` | `hornero-miracle-wm.desktop` (`Exec=miracle-wm`, `DesktopNames=miracle-wm;`) | `I3Backend` (`variant="miracle"`): `workspaces`, `dpms`, `workspaceEvents`, `workspaceFocus`, `monitorPower` (`allWindowSummaries` empty) | `miracle` (`ipc_binary: miraclemsg`, `capabilities: detection`, keybind/rule mutations read-only) | `miracle-wm-portals.conf` (`ScreenCast=wlr;`, `Screenshot=wlr;`) | **`NOT RUN`** |
| `compositors/labwc-desktop-baseline` | `labwc` | `hornero-labwc.desktop` (`Exec=labwc`, `DesktopNames=labwc;`) | `LabwcBackend`: `available: false`, `connected: false`, `ext-workspace-unsupported-by-quickshell` (generic Wayland toplevels only) | `labwc` (`ipc_binary: labwc`, `capabilities: detection`) | `labwc-portals.conf` (`ScreenCast=wlr;`, `Screenshot=wlr;`) | **`NOT RUN`** |

### 3.2 What Was Validated Statically & via Contract Checks

For all five `scenarios/compositors/*-desktop-baseline.yaml` scenarios:

1. **Scenario Schema & Matrix Integrity:**
   - Validated against `src/hornero_qa/schemas/scenario.schema.json` (`requires.engine: native`, `requires.compositor`, `outputs: 1`, `resolution: 1280x800`, `covers: [config#207, shell#778, shell#780]`).
   - Verified `docs/scenario-triage.yaml` (`decision: fix`, `NOT RUN` rationale, no `PASS` claim) and `hornero-qa matrix --check` (`Never executed`).
   - Checked all shell probes with `bash -n`, all key chords with `hornero_qa.keys.parse_key`, action counts against `budget.max_actions`, and `media` lists against recorded `screenshot` step names.
2. **`HorneroOS/config` Session, Autostart, Portal & Keybind Parity:**
   - Confirmed `super+d` (`horneroctl apps launch` -> `qs ipc call drawers toggle launcher`), `super+shift+b` (`drawers toggle layoutPicker`), `super+comma` (`controlCenter open appearance`), and `super+l` (`lock lock`) exist in all five compositor configurations.
   - Confirmed `super+1` and `super+2` workspace/tag bindings are exercised only where configured (`sway`, `scroll`, `mango`), and intentionally omitted for `miracle-wm` and `labwc`.
   - Confirmed `*-portals.conf` filenames match `DesktopNames` and route `ScreenCast=wlr;` and `Screenshot=wlr;` (`xdg-desktop-portal-wlr`), matching the `gdbus introspect ... org.freedesktop.portal.ScreenCast` probes.
3. **`HorneroOS/shell` IPC & Capability Parity:**
   - Verified all `qs ipc call` targets (`wallpaper list`, `debug bars`, `drawers state launcher`, `drawers state layoutPicker`, `lock isLocked`) against `Shortcuts.qml`, `Drawers.qml`, `Lock.qml`, and `WallpaperGalleryHost.qml`.
   - Verified `I3Backend.qml`, `MangoBackend.qml`, and `LabwcBackend.qml` capability maps match the scenario descriptions and `shell#780` contract (no fabricated window lists on `I3Backend`; `workspaces: false` on `MangoBackend`; `available: false` and honest `ext-workspace-unsupported-by-quickshell` on `LabwcBackend`).
4. **`HorneroOS/hornero` CLI Parity:**
   - Verified `horneroctl appearance theme get` output includes `hornero-signal-day`.
   - Verified `horneroctl --json compositor detect` returns `.data.backend` (`sway`, `scroll`, `mango`, `miracle`, `labwc`) and `.data.capabilities == "detection"`.

### 3.3 Fixes Applied to Scenario Specs (`HorneroOS/qa`)

- **All five experimental scenarios (`sway`, `scroll`, `mangowc`, `miraclewm`, `labwc`):**
  - Fixed invalid key chord `key: super+comma` -> `key: super+,` (`hornero_qa.keys.parse_key` maps `,` via `_CHARS`, whereas `super+comma` raised `KeySpecError: unknown key 'comma'`).
  - Added `horneroctl --json compositor detect` proof assertions verifying the expected backend ID (`sway`, `scroll`, `mango`, `miracle`, `labwc`) and honest `detection`-only CLI capability reporting.
- **`miraclewm-desktop-baseline.yaml`:**
  - Updated `instruction` to match the actual `steps`/`proof` probe (`Wayland runtime socket` rather than claiming direct inspection of an unexported i3-IPC socket env var).
  - Hardened the Wayland socket probe so `WAYLAND_DISPLAY` works whether relative (`wayland-0`) or absolute, falling back to `wayland-0` if unset.
- **`labwc-desktop-baseline.yaml`:**
  - Aligned process probe to `pgrep -xo labwc` (matching `hornero_qa.engines.native` and the sibling compositor scenarios).

---

## 4. Known Gaps & What Remains `NOT RUN`

1. **No Live Compositor Binaries or KVM Ready Images:**
   - `hornero_qa.image._compositor_packages` and `guest/qa-session.sh` currently build/boot only `hyprland` and `niri` images.
   - Live execution of `sway`, `scroll`, `mango`, `miracle-wm`, and `labwc` sessions (startup, real input chords, bar rendering, workspace/tag switching, `ControlCenter` focus/Escape dismissal, PAM lock/unlock, `xdg-desktop-portal-wlr` ScreenCast advertisement, and `/tmp/qs.log` zero-QML-error check) remains **`NOT RUN`**.
2. **Harness SSH Environment Coverage (`src/hornero_qa/engines/native.py`):**
   - `NativeEngine.probe()` currently exports `SWAYSOCK`, `SCROLLSOCK`, and `LABWC_PID`, but does not yet export `MANGO_INSTANCE_SIGNATURE` or `MIRACLESOCK`/`I3SOCK` for SSH probe commands.
3. **Config Packaging Nuances Observed (`HorneroOS/config`):**
   - `desktop/mango/config.conf` sources `~/.config/mango/*.conf` rather than relative includes, so package-only runs require seeded user files under `~/.config/mango/`.
   - `desktop/miracle-wm/config.yaml` does not invoke `dbus-update-activation-environment` or bind `KEY_1`/`KEY_2` workspace switches (hence `miraclewm-desktop-baseline.yaml` omits workspace-switch steps).
4. **Control Center Window Focus Off Hyprland/Niri (`HorneroOS/shell`):**
   - `Compositor.focusWindowByAppIdAndTitlePrefix()` currently dispatches only on `hyprland` and `niri`; on experimental compositors, `super+comma` relies on the compositor focusing the newly mapped floating `Hornero Settings` window before `Escape` closes it.
