# Hornero QA

[![ci](https://github.com/HorneroOS/qa/actions/workflows/ci.yml/badge.svg)](https://github.com/HorneroOS/qa/actions/workflows/ci.yml)
[![Evidence staleness](https://github.com/HorneroOS/qa/actions/workflows/evidence-staleness.yml/badge.svg)](https://github.com/HorneroOS/qa/actions/workflows/evidence-staleness.yml)
[![License: MIT](https://img.shields.io/github/license/HorneroOS/qa)](LICENSE)

System-level graphical, end-to-end, visual and agentic acceptance for
[HorneroOS](https://github.com/HorneroOS), the Arch-based workstation
operating-system family (Desktop · Studio · Gaming).

Hornero QA boots a real Hornero composition (shell + config + horneroctl at
exact SHAs) in QEMU/KVM, drives it through the keyboard and pointer like a
user, proves outcomes with screenshots, visual anchors and read-only guest
probes, and writes an evidence bundle for every run.

> The website says "this is Hornero OS". Hornero QA answers "this exact state
> existed, ran and was tested".

## Status

Native engine, scenario/evidence model, compositor-specific ready-image
builder for Hyprland and Niri, and the first product journeys (smoke, layouts,
Layout Picker, drawers, notifications, lock, themes, regressions, perf) run
today, deterministically or with model-agnostic agentic adapters
([docs/AGENTIC.md](docs/AGENTIC.md)). See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md),
[docs/SCENARIOS.md](docs/SCENARIOS.md), [docs/IMAGES.md](docs/IMAGES.md) and
[docs/MEDIA.md](docs/MEDIA.md).

The tracked scenario execution ledger is [docs/SCENARIO-MATRIX.md](docs/SCENARIO-MATRIX.md).
Regenerate it with `uv run hornero-qa matrix`; CI checks it without starting a VM.
Record a keep/fix/retire decision for every scenario in
[docs/scenario-triage.yaml](docs/scenario-triage.yaml). Only complete run bundles
can produce PASS/FAIL results; screenshot provenance alone is reported as
unverified evidence.

The Studio evidence gate is separate from the scenario execution ledger. It
fails closed until every required Studio outcome has owner-approved fixtures,
complete pinned evidence bundles, and human review. It can recommend owner
review; it never changes Hornero's edition maturity. See
[docs/STUDIO-ACCEPTANCE.md](docs/STUDIO-ACCEPTANCE.md).

## Evidence and the Hornero Signal redesign

[Hornero Signal](https://github.com/HorneroOS/docs/blob/main/development/rfc-0001-hornero-signal.md)
replaced the previous Material-derived appearance in November 2026. Evidence
recorded before that change documents the previous appearance and is not
evidence for Signal surfaces; keep it as history, do not relabel it. Signal
acceptance follows RFC 0001 §7.1: every claim states where it ran (real
host, VM or CI), virtual outputs are labelled as such, and concept renders
are never presented as captures. See [docs/MEDIA.md](docs/MEDIA.md) for the
capture provenance rules.

## Perf/motion harness (M3)

Reproducible Living Desktop performance and anti-flicker evidence without a
human host: guest scenarios `perf/motion-*` plus a host-offscreen lane.
Artifacts land under `~/.cache/hornero-qa-perf/` (never `/tmp`). See
[docs/PERF-MOTION.md](docs/PERF-MOTION.md) for exact commands, budgets and
the honest offscreen limits (no GPU/120 Hz claims).

## Quick start

### Check scenarios without a VM

From a Git checkout with `uv`, run:

```sh
uv run --locked hornero-qa check
```

This validates all scenario YAML against `scenario.schema.json`,
checks that referenced anchors exist, verifies `docs/SCENARIO-MATRIX.md`
with `matrix --check`, and runs the evidence bloat guard on Git-tracked
files. It stops at the first failing stage. No `/dev/kvm`, QEMU or ready
QCOW2 image is required.

### Run scenarios in a VM

Requirements: Linux host with `/dev/kvm`, QEMU, `uv`, and a Hornero QA ready
image (see [docs/IMAGES.md](docs/IMAGES.md)).

```sh
uv run hornero-qa doctor            # host checks (KVM, QEMU, image, memory)
uv run hornero-qa list              # scenarios
uv run hornero-qa run smoke/desktop-ready
uv run hornero-qa inspect ~/.local/share/hornero/qa/runs/<run-id>
uv run hornero-qa studio-gate
```

## What lives here (and what does not)

Product and system acceptance lives here. Unit, component and repo-local
tests stay in their owning repositories
([`HorneroOS/shell`](https://github.com/HorneroOS/shell),
[`HorneroOS/config`](https://github.com/HorneroOS/config),
[`HorneroOS/hornero`](https://github.com/HorneroOS/hornero),
[`HorneroOS/greeter`](https://github.com/HorneroOS/greeter),
[`HorneroOS/website`](https://github.com/HorneroOS/website)).
See the boundary table in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md#1-boundary).

## License

MIT. Hornero QA integrates GPL tools such as os-autoinst only as external
processes; no GPL code is copied into this repository.

---

[Website](https://www.horneroos.com) ·
[Docs](https://www.horneroos.com/docs) ·
[`HorneroOS/shell`](https://github.com/HorneroOS/shell) ·
[`HorneroOS/config`](https://github.com/HorneroOS/config) ·
[`HorneroOS/hornero`](https://github.com/HorneroOS/hornero) ·
[Issues](https://github.com/HorneroOS/qa/issues) ·
[License](LICENSE)
