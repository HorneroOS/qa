# Upgrade-reload contract: replacing QML under a live Quickshell

## Incident (2026-12-01, host `hornero`, as reported)

Quickshell was launched at 11:30 against `hornero-shell` 1.3.9. At 11:41
`pacman` upgraded the package to 1.13.0 under the live process. The hot reload
left **zero layer surfaces** (`hyprctl layers` empty) while the `quickshell`
process stayed alive; only relaunching Quickshell revived the desktop. The
installed 1.13.0 shell works correctly when started after the upgrade.

This is recorded as the regression guarded by
`scenarios/upgrades/shell-reload-after-upgrade.yaml`. The incident narrative
above is operator-reported; no QA evidence bundle for it exists yet, and no PASS is claimed anywhere in this repository for this contract.

## Contract

Atomically replacing the installed QML tree under a live Quickshell must
never leave it as a **silent zombie** (process alive, zero surfaces, no
error). Exactly two outcomes are acceptable:

1. the shell's surfaces survive or reload (bars still report geometry and
   Hyprland still lists layer surfaces), or
2. the process exits promptly with a clear, logged error, so a supervisor
   or the user can restart it — instead of hanging surfaceless.

Outcome 2 is **not** a scenario PASS: the scenario's proof requires live
surfaces. A reviewer classifies a clean logged exit as a distinct,
non-silent failure, never upgraded to PASS.

## Why this can happen (analysis, not yet proven on a guest)

- **Inode swap vs in-place write.** Package managers install each file by
  writing a temporary file and renaming it over the old one: the path stays,
  the inode changes. A file watcher armed on the old inode, or a watcher
  that is re-armed only for paths it already tracks, can silently stop
  reporting changes — or report a deletion with no follow-up creation.
- **Reload clears before it rebuilds.** A QML hot reload typically tears
  down the old component tree (destroying every layer surface) before the
  new tree is instantiated. If the new load then fails — a changed import,
  a type that moved between package versions, a stale compiled cache — the
  process is left with the teardown done and nothing rebuilt: alive and
  surfaceless.
- **QML disk cache.** Compiled QML cache entries are keyed by source URL
  and timestamp/inode metadata; a mixed old/new tree (some files already
  replaced, others not yet) can load an inconsistent component set that
  fails part-way, after sibling surfaces were already destroyed.

These mechanisms explain the observed shape (old binary fine, new binary
fine when cold-started, live upgrade zombie) but remain hypotheses until
the guest scenario below runs.

## How the scenario reproduces it

`scenarios/upgrades/shell-reload-after-upgrade.yaml` (guest lane, `native`
engine, Hyprland):

1. Setup resolves the live QML tree (`~/.config/quickshell` or
   `/etc/xdg/quickshell/hornero`), copies it to the QA state dir as the
   staged tree, and records `qs ipc call debug bars` as the baseline.
2. Setup atomically replaces the live `shell.qml` the way pacman does:
   write `shell.qml.new`, then `mv` (rename) over `shell.qml`, and asserts
   the inode actually changed. The replacement is the same content plus an
   inert comment, so any failure is the reload mechanism, not new code.
3. Proof requires, after a settle window: the shell process alive,
   `debug bars` still reporting a screen, and `hyprctl layers` non-empty.

## Status: NOT RUN

The fast gate validates the scenario, its atomic-replace mechanics and its
proof statically (`tests/test_upgrade_reload_scenario.py`), but no tracked
KVM bundle has executed it. `QT_QPA_PLATFORM=offscreen` cannot express this
contract: offscreen Quickshell creates no Wayland layer surfaces, so
"zero surfaces" is indistinguishable from normal there. Do not run an
offscreen variant and call it evidence.

Exact command for the guest/KVM lane, on a KVM host with a ready image:

```sh
cd HorneroOS/qa
uv run hornero-qa run upgrades/shell-reload-after-upgrade --engine native
uv run hornero-qa matrix   # after the bundle is tracked, regenerate the matrix
```

On the live `hornero` host the equivalent manual probe is read-only until
the replace step, which must only be run in a disposable guest — never
against the operator's running session:

```sh
hyprctl layers
qs ipc call debug bars
pgrep -a -x quickshell
```
