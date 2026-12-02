"""Deterministic scenario runner.

One attempt = boot a throwaway overlay -> wait for the desktop -> setup ->
steps (action lane, synchronised on the screen) -> proof (observation lane
only) -> classify -> evidence bundle. `--repeat N` runs N independent
attempts and reports flakiness instead of hiding it.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import platform
import re
import shlex
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from hornero_qa import __version__
from hornero_qa.agentic import (
    DRIVER_IN,
    HISTORY_MAX,
    REVIEW_IN,
    _masked,
    apply_review,
    run_adapter,
    validate_driver_reply,
    validate_review,
)
from hornero_qa.engines.native import NativeEngine, ProbeResult, read_image_info
from hornero_qa.evidence import Bundle
from hornero_qa.report import write_report
from hornero_qa.scenario import REPO_ROOT, Scenario
from hornero_qa.state import QAState
from hornero_qa.taxonomy import FailureClass, QAError, Verdict, is_regression
from hornero_qa.vision import (
    Anchor,
    Array,
    Rect,
    blank_frame,
    builtin_tokens,
    changed,
    check_contrast_probe,
    frame_sha256,
    load_frame,
    match_anchor,
    scheme_tokens,
    still,
)

ANCHORS_DIR = REPO_ROOT / "anchors"
SIGNAL_QML = "~/.config/quickshell/services/Signal.qml"
SIGNAL_SCHEME = '"${XDG_STATE_HOME:-$HOME/.local/state}/hornero/signal/scheme.json"'
POLL_S = 0.25
SSH_FAILED = 255


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as image:
        for chunk in iter(lambda: image.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


@dataclass
class RunOptions:
    image: Path
    repeat: int = 1
    boot_timeout_s: float = 240.0
    shell_timeout_s: float = 90.0
    anchors_dir: Path = ANCHORS_DIR
    mem_mb: int = 2048
    # Agentic mode (docs/AGENTIC.md): adapter commands; None = deterministic.
    driver: list[str] | None = None
    reviewer: list[str] | None = None
    sandbox: bool = True


_COMPOSITOR_PROCESS_PROBES: dict[str, str] = {
    "hyprland": "pgrep -x Hyprland || pgrep -x Hyprland-bin",
    "niri": "pgrep -x niri",
    "sway": "pgrep -x sway",
    "scroll": "pgrep -x scroll",
    "miraclewm": "pgrep -x miracle-wm",
    "mangowc": "pgrep -x mango",
    "labwc": "pgrep -x labwc",
}


@dataclass
class _Attempt:
    scenario: Scenario
    engine: NativeEngine
    bundle: Bundle
    opts: RunOptions
    deadline: float = 0.0
    actions: int = 0
    tokens: dict[str, str] = field(default_factory=dict)
    baseline: Array | None = None
    frame_path: Path = Path()
    hidden: Path = Path()
    ssh_key: Path | None = None
    blank_heads: list[int] = field(default_factory=list)

    # ------------------------------------------------------------ helpers --
    def _verify_resolution(self, img: Array, head: int = 0) -> None:
        if head == 0 and (img.shape[1], img.shape[0]) != self.scenario.resolution:
            w, h = self.scenario.resolution
            raise QAError(
                FailureClass.HARNESS,
                f"captured resolution {img.shape[1]}x{img.shape[0]} != scenario resolution {w}x{h}",
            )

    def grab(self, head: int = 0) -> Array:
        path = self.frame_path.with_name(f"frame-h{head}.png")
        self.engine.screenshot(path, head)
        return load_frame(path)

    def keep(self, name: str, extra: dict[str, Any] | None = None) -> list[str]:
        kept = []
        self.blank_heads = []
        for head in range(self.scenario.outputs):
            img = self.grab(head)
            self._verify_resolution(img, head)
            if blank_frame(img):
                self.blank_heads.append(head)
            suffix = f"-h{head}" if self.scenario.outputs > 1 else ""
            dst = self.bundle.screenshot(
                self.frame_path.with_name(f"frame-h{head}.png"), name + suffix, extra
            )
            kept.append(dst.name)
        return kept

    def budget(self) -> None:
        if time.monotonic() > self.deadline:
            raise QAError(FailureClass.TIMEOUT, f"wall budget {self.scenario.wall_s}s exhausted")

    def count_action(self) -> None:
        self.actions += 1
        if self.actions > self.scenario.max_actions:
            raise QAError(FailureClass.HARNESS, f"action budget {self.scenario.max_actions} exceeded")
        self.baseline = self.grab()

    def probe(self, command: str, timeout: float = 20.0) -> ProbeResult:
        r = self.engine.probe(command, timeout=timeout)
        if r.rc == SSH_FAILED:
            if not self.engine.alive():
                raise QAError(FailureClass.BOOT, "guest died during the run")
            # One retry with a live engine: a single reset connection (NAT
            # hiccup, or a guest-side death mid-command) must not mask the
            # product signal as a harness inconclusive. The retry either
            # succeeds or confirms the transport is really down.
            r = self.engine.probe(command, timeout=timeout)
        return r

    # ------------------------------------------------------------- phases --
    def boot(self) -> None:
        engine = self.scenario.requires.get("engine", "native")
        if engine != "native":
            # Never run a scenario on an engine it did not ask for.
            raise QAError(
                FailureClass.HARNESS, f"engine {engine!r} is not available (docs/ARCHITECTURE.md §4)"
            )
        image_info = read_image_info(self.engine.image)
        compositor = str(image_info.get("compositor", "hyprland"))
        required_compositor = self.scenario.requires.get("compositor")
        if required_compositor and required_compositor != compositor:
            raise QAError(
                FailureClass.PROVISIONING,
                f"scenario requires {required_compositor}, ready image provides {compositor}",
            )
        self.engine.start()
        if not self.engine.wait_ssh(self.opts.boot_timeout_s):
            cls = (
                FailureClass.BOOT if "login:" not in self.engine.serial_text() else FailureClass.PROVISIONING
            )
            raise QAError(cls, f"guest not reachable over SSH after {self.opts.boot_timeout_s:.0f}s")
        end = time.monotonic() + self.opts.shell_timeout_s
        while time.monotonic() < end:
            if self.probe("qs ipc call drawers list", timeout=10).rc == 0:
                break
            time.sleep(1.0)
        else:
            process = _COMPOSITOR_PROCESS_PROBES.get(compositor, f"pgrep -x {shlex.quote(compositor)}")
            if self.probe(process).rc != 0:
                raise QAError(FailureClass.PROVISIONING, f"{compositor} session never started")
            if self.probe("pgrep -x qs || pgrep -x quickshell").rc != 0:
                raise QAError(FailureClass.PRODUCT_CRASH, "shell process not running after session start")
            raise QAError(FailureClass.PRODUCT, "shell running but its IPC never answered")
        self.bundle.action("ready", serial=_markers(self.engine.serial_text()))
        self.settle()
        if "resolution" not in self.scenario.setup and self.scenario.resolution == (1280, 800):
            self._verify_resolution(self.grab(0))

    def load_tokens(self) -> None:
        """Resolve Signal role tokens for the theme the shell is showing.

        Colour probes compare against the applied theme: the live scheme
        when its id matches the shell's theme, else the shell's built-in
        role table for that id. Missing tokens leave probes on their
        `fallback_hex`; the bundle records how many roles resolved."""
        theme = self.probe("qs ipc call signal theme")
        theme_id = theme.stdout.strip() if theme.rc == 0 else ""
        logs = self.bundle.root / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        scheme = self.probe(f"cat {SIGNAL_SCHEME}")
        if scheme.rc == 0:
            (logs / "signal-scheme.json").write_text(scheme.stdout + "\n", encoding="utf-8")
            with contextlib.suppress(ValueError):
                if json.loads(scheme.stdout).get("id") == theme_id:
                    self.tokens = scheme_tokens(scheme.stdout)
        if not self.tokens and theme_id:
            qml = self.probe(f"cat {SIGNAL_QML}")
            if qml.rc == 0:
                with contextlib.suppress(ValueError):
                    self.tokens = builtin_tokens(qml.stdout, theme_id)
        self.bundle.action("tokens", theme=theme_id, roles=len(self.tokens))

    def settle(self, stable_s: float = 1.0, timeout: float = 20.0) -> bool:
        end = time.monotonic() + timeout
        prev = self.grab()
        since = time.monotonic()
        while time.monotonic() < end:
            time.sleep(POLL_S)
            cur = self.grab()
            if not still(prev, cur):
                since = time.monotonic()
            elif time.monotonic() - since >= stable_s and not blank_frame(cur):
                return True
            prev = cur
        return False

    def setup(self) -> None:
        s = self.scenario.setup
        # Product setup goes through the product CLI: if horneroctl cannot
        # apply a theme or layout, that is the product failing, not QA.
        cmds: list[tuple[str, FailureClass]] = []
        raw_commands = list(s.get("commands", []))
        cmd_blob = "\n".join(raw_commands)
        needs_res_sync = "resolution" in s or (
            "resolution" in self.scenario.requires
            and self.scenario.outputs == 1
            and self.scenario.resolution != (1280, 800)
            and "hl.monitor" not in cmd_blob
            and "niri msg output" not in cmd_blob
        )
        if needs_res_sync:
            w, h = self.scenario.resolution
            compositor = getattr(self.engine, "compositor", "hyprland")
            cmds.append((_resolution_sync_command(compositor, w, h), FailureClass.HARNESS))
        if "theme" in s:
            cmds.append((f"horneroctl appearance theme set {_q(s['theme'])} --yes", FailureClass.PRODUCT))
        if "layout" in s:
            cmds.append((f"horneroctl shell preset apply {_q(s['layout'])} --yes", FailureClass.PRODUCT))
        if "motion_profile" in s:
            cmds.append((_motion_profile_command(str(s["motion_profile"])), FailureClass.PRODUCT))
        cmds += [(c, FailureClass.HARNESS) for c in raw_commands]
        for cmd, cls in cmds:
            r = self.probe(cmd, timeout=60)
            self.bundle.action("setup", run=cmd, rc=r.rc, stdout=r.stdout[-400:], stderr=r.stderr[-400:])
            if r.rc == SSH_FAILED:
                raise self._transport_error(f"setup {cmd}")
            if r.rc != 0:
                out = (r.stdout + " " + r.stderr).strip()[-300:]
                raise QAError(cls, f"setup failed (rc={r.rc}): {cmd}: {out}")
        if cmds:
            # Presets/themes/modes reload asynchronously; wait for the desktop to settle.
            time.sleep(0.5)
            self.settle(stable_s=1.5, timeout=30)
            self._verify_resolution(self.grab(0))

    def start_recording(self) -> dict[str, Any] | None:
        if not self.scenario.record_enabled:
            return None
        rec = self.scenario.record
        profile = str(rec.get("profile", "youtube-fhd"))
        default_fps = 30 if profile in ("website-preview", "lightweight") else 60
        fps = int(rec.get("fps", default_fps))
        raw_name = str(rec.get("output_name", f"{self.scenario.id.replace('/', '-')}.mkv"))
        output_name = _q(raw_name)
        if not output_name.endswith((".mkv", ".mp4", ".webm")):
            output_name = f"{output_name}.mkv"
        run_id = self.bundle.run["run_id"]
        remote_path = f"/tmp/hornero-qa-{run_id}-{output_name}"
        pid_file = f"/tmp/hornero-qa-{run_id}-rec.pid"
        rec_log = f"/tmp/hornero-qa-{run_id}-rec.log"
        if self.scenario.outputs > 1:
            compositor = getattr(self.engine, "compositor", "hyprland")
            if compositor == "niri":
                out_expr = (
                    'out=$(niri msg --json outputs | jq -r \'if type == "object" then '
                    '(keys[0] // "Virtual-1") else (.[0].name // "Virtual-1") end\')'
                )
            else:
                out_expr = "out=$(hyprctl monitors -j | jq -r '.[0].name // \"Virtual-1\"')"
            rec_cmd = f'wf-recorder -o "$out" -r {fps} -f {shlex.quote(remote_path)}'
            start_cmd = (
                "command -v wf-recorder >/dev/null && "
                f"{out_expr} && "
                f"nohup {rec_cmd} "
                f">{shlex.quote(rec_log)} 2>&1 </dev/null & echo $! > {shlex.quote(pid_file)}"
            )
        else:
            start_cmd = (
                "command -v wf-recorder >/dev/null && "
                f"nohup wf-recorder -r {fps} -f {shlex.quote(remote_path)} "
                f">{shlex.quote(rec_log)} 2>&1 </dev/null & echo $! > {shlex.quote(pid_file)}"
            )
        r = self.probe(start_cmd, timeout=15)
        if r.rc == SSH_FAILED:
            raise self._transport_error("start wf-recorder")
        if r.rc != 0:
            out = (r.stdout + " " + r.stderr).strip()[-300:]
            raise QAError(FailureClass.HARNESS, f"failed to start wf-recorder (rc={r.rc}): {out}")
        self.bundle.action(
            "record_start",
            profile=profile,
            fps=fps,
            output_name=output_name,
            remote=remote_path,
        )
        return {
            "profile": profile,
            "fps": fps,
            "output_name": output_name,
            "remote_path": remote_path,
            "pid_file": pid_file,
        }

    def stop_recording(self, state: dict[str, Any]) -> Path | None:
        remote_path = str(state["remote_path"])
        pid_file = str(state["pid_file"])
        output_name = str(state["output_name"])
        stop_cmd = (
            f"if [ -f {shlex.quote(pid_file)} ]; then "
            f"pid=$(cat {shlex.quote(pid_file)}); "
            'kill -INT "$pid" 2>/dev/null || true; '
            'for _ in $(seq 1 50); do kill -0 "$pid" 2>/dev/null || break; sleep 0.1; done; '
            f"rm -f {shlex.quote(pid_file)}; fi; "
            f"test -s {shlex.quote(remote_path)}"
        )
        r = self.probe(stop_cmd, timeout=20)
        if r.rc != 0:
            self.bundle.action(
                "record_error",
                output_name=output_name,
                rc=r.rc,
                detail=(r.stdout + " " + r.stderr).strip()[-300:],
            )
            return None
        rec_dir = self.bundle.root / "recordings"
        rec_dir.mkdir(parents=True, exist_ok=True)
        local_path = rec_dir / output_name
        self.engine.fetch_file(remote_path, local_path)
        self.probe(f"rm -f {shlex.quote(remote_path)}", timeout=10)
        digest = _sha256_file(local_path)
        sidecar = {
            "schema": "hornero.qa.recording/1",
            "file": local_path.name,
            "sha256": digest,
            "run_id": self.bundle.run["run_id"],
            "scenario": self.bundle.run.get("scenario"),
            "profile": state["profile"],
            "fps": state["fps"],
            "product": self.bundle.run.get("product", {}),
            "environment": self.bundle.run.get("environment", {}),
        }
        local_path.with_suffix(".json").write_text(json.dumps(sidecar, indent=2) + "\n", encoding="utf-8")
        self.bundle.action("record_stop", file=local_path.name, sha256=digest)
        return local_path

    def steps(self) -> None:
        for i, step in enumerate(self.scenario.steps):
            self.budget()
            note = step.get("note")
            kind = next((k for k in step if k != "note"), "note")
            val: Any = step.get(kind)
            self.bundle.action(kind, step=i, value=val, note=note)
            if kind == "key":
                self.count_action()
                self.engine.key(val)
            elif kind == "type":
                self.count_action()
                self.engine.type_text(val)
            elif kind == "pointer":
                self.count_action()
                self.engine.pointer(val["x"], val["y"], val.get("click"), int(val.get("glide", 1)))
            elif kind == "scroll":
                self.count_action()
                self.engine.scroll(int(val))
            elif kind == "wait":
                ok = self.wait(val)
                self.bundle.action("wait_result", step=i, ok=ok)
            elif kind == "pause":
                time.sleep(float(val))
            elif kind == "hover":
                self.count_action()
                self.hover(i, val)
            elif kind == "screenshot":
                self.keep(val, {"step": i})
            elif kind in ("probe", "anchor", "contrast_probe"):
                rec = self.check(kind, val, f"step {i}")
                if not rec["ok"]:
                    raise QAError(FailureClass.PRODUCT, f"step {i} {kind} failed: {rec['detail']}")

    def _layout_outputs(self) -> list[tuple[float, float, float, float]]:
        """Logical (x, y, width, height) of each active output."""
        if getattr(self.engine, "compositor", "hyprland") == "niri":
            r = self.probe("niri msg --json outputs", timeout=15)
            if r.rc != 0:
                raise QAError(FailureClass.HARNESS, f"niri outputs probe failed (rc={r.rc}): {r.stderr}")
            raw = json.loads(r.stdout)
            outputs = raw.values() if isinstance(raw, dict) else raw
            boxes = [
                (
                    float(o["logical"]["x"]),
                    float(o["logical"]["y"]),
                    float(o["logical"]["width"]),
                    float(o["logical"]["height"]),
                )
                for o in outputs
                if isinstance(o, dict) and isinstance(o.get("logical"), dict)
            ]
            if not boxes:
                w, h = self.scenario.resolution
                return [(0.0, 0.0, float(w), float(h))]
            return boxes
        r = self.probe("hyprctl monitors -j", timeout=15)
        if r.rc != 0:
            raise QAError(FailureClass.HARNESS, f"hyprctl monitors failed (rc={r.rc}): {r.stderr}")
        mons = json.loads(r.stdout)
        if not mons:
            w, h = self.scenario.resolution
            return [(0.0, 0.0, float(w), float(h))]
        return [
            (float(m["x"]), float(m["y"]), float(m["width"]) / m["scale"], float(m["height"]) / m["scale"])
            for m in mons
        ]

    def _layout_box(self) -> tuple[float, float]:
        """Logical bounding box (width, height) of all outputs: the QMP tablet spans it."""
        boxes = self._layout_outputs()
        width = max(x + w for x, _y, w, _h in boxes)
        height = max(y + h for _x, y, _w, h in boxes)
        return float(width), float(height)

    def _away_point(self) -> tuple[float, float]:
        """Center of the primary output, clear of all edge bars and monitor seams."""
        x, y, w, h = self._layout_outputs()[0]
        return x + w / 2.0, y + h / 2.0

    def _point(self, x: float, y: float, glide: int = 6) -> None:
        w, h = self._layout_box()
        self.engine.pointer(min(max(x / w, 0.0), 1.0), min(max(y / h, 0.0), 1.0), None, glide)

    def hover(self, step: int, spec: dict[str, Any]) -> None:
        """Open a popout (or park the pointer) with real pointer input.

        Bar and trigger geometry come from `debug bars`, so presets, scales and
        icon sets can change without moving hard-coded coordinates."""
        if spec.get("away"):
            ax, ay = self._away_point()
            self._point(ax, ay)
            time.sleep(1.4)
            self.bundle.action("hover_away", step=step)
            return
        name, edge = spec["popout"], spec["edge"]
        bars = json.loads(self.probe("qs ipc call debug bars", timeout=15).stdout or "[]")
        bar = next((b for b in bars if b.get("edge") == edge and b.get("visible")), None)
        seen: list[str] = []
        found: tuple[float, float] | None = None
        if bar is not None:
            pts: list[tuple[float, float]] = []
            for isl in bar.get("islands", []):
                for g in isl.get("groups", []):
                    _name, vis, gw, gh, gx, gy = g[:6]
                    if not vis or gw <= 0 or gh <= 0:
                        continue
                    if edge in ("top", "bottom"):
                        pts += [(gx + d, gy + gh / 2) for d in range(2, int(gw), 12)]
                        pts.sort(key=lambda p: -p[0])
                    else:
                        pts += [(gx + gw / 2, gy + d) for d in range(2, int(gh), 12)]
                        pts.sort(key=lambda p: -p[1])
            for x, y in pts:
                self._point(x, y, glide=4)
                time.sleep(0.45)
                cur = self.probe("qs ipc call debug dump | jq -r .popout.name", timeout=15).stdout.strip()
                if cur == name:
                    time.sleep(0.9)
                    found = (x, y)
                    break
                if cur and cur not in seen:
                    seen.append(cur)
                if cur:  # a different popout is open: leave so it closes before the next trigger
                    ax, ay = self._away_point()
                    self._point(ax, ay)
                    time.sleep(1.0)
        msg = f"found {name} at {found}" if found else f"not found; popouts seen: {' '.join(seen)}"
        self.bundle.action("hover", step=step, popout=name, edge=edge, found=bool(found), detail=msg)
        logs = self.bundle.root / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        (logs / f"hover-{edge}-{name}.txt").write_text(msg + "\n", encoding="utf-8")
        if not found:
            raise QAError(
                FailureClass.PRODUCT, f"step {step}: popout {name!r} never opened from the {edge} bar: {msg}"
            )

    def wait(self, spec: dict[str, Any]) -> bool:
        """Screen synchronisation. Timeouts are recorded, never asserted: proof decides."""
        ignore = [Rect(**r) for r in spec.get("ignore", [])]
        end = time.monotonic() + float(spec.get("timeout", 5.0))
        if spec.get("changed", False) and self.baseline is not None:
            while not changed(self.baseline, self.grab(), ignore):
                if time.monotonic() > end:
                    return False
                time.sleep(POLL_S / 2)
        stable = float(spec.get("stable", 0.0))
        if stable > 0:
            prev = self.grab()
            since = time.monotonic()
            while time.monotonic() - since < stable:
                if time.monotonic() > end:
                    return False
                time.sleep(POLL_S)
                cur = self.grab()
                if not still(prev, cur, ignore):
                    since = time.monotonic()
                prev = cur
        return True

    def check(self, kind: str, spec: Any, where: str) -> dict[str, Any]:
        if kind == "probe":
            rec = self.check_probe(spec)
        elif kind == "anchor":
            rec = self.check_anchor(spec)
        elif kind == "contrast_probe":
            rec = self.check_contrast(spec)
        else:  # screenshot
            kept = self.keep(spec, {"proof": True})
            ok = not self.blank_heads
            rec = {
                "kind": "screenshot",
                "ok": ok,
                "detail": kept if ok else f"blank heads {self.blank_heads}",
            }
        rec["where"] = where
        self.bundle.assertion(rec)
        return rec

    def _transport_error(self, what: str) -> QAError:
        """Classify a post-retry SSH 255: a command can break its own
        connection while the product dies underneath (HorneroOS/shell#24:
        the lock IPC kills the shell and its reply never comes back). A
        definitely-dead shell is product signal; anything else is unknown.
        """
        if self.shell_alive() is False:
            return QAError(FailureClass.PRODUCT_CRASH, f"{what} broke its connection and the shell died")
        return QAError(FailureClass.HARNESS, f"{what}: probe transport failed")

    def check_probe(self, spec: dict[str, Any]) -> dict[str, Any]:
        end = time.monotonic() + float(spec.get("retry_s", 0))
        while True:
            r = self.probe(spec["run"])
            if r.rc == SSH_FAILED:
                raise self._transport_error(f"probe {spec['run']}")
            ok, why = _probe_ok(spec, r)
            if ok or time.monotonic() > end:
                if "save" in spec:
                    (self.bundle.root / "logs" / spec["save"]).write_text(r.stdout + "\n", encoding="utf-8")
                return {
                    "kind": "probe",
                    "run": spec["run"],
                    "ok": ok,
                    "rc": r.rc,
                    "stdout": r.stdout[-600:],
                    "stderr": r.stderr[-600:],
                    "detail": why,
                }
            time.sleep(0.5)

    def check_anchor(self, spec: dict[str, Any]) -> dict[str, Any]:
        path = self.opts.anchors_dir / f"{spec['id']}.json"
        if not path.exists():
            raise QAError(FailureClass.HARNESS, f"anchor {spec['id']} not found at {path}")
        anchor = Anchor.load(path)
        expect = spec.get("expect", "present")
        end = time.monotonic() + float(spec.get("timeout", 5.0))
        while True:
            try:
                res = match_anchor(anchor, self.grab(), expect, self.tokens)
            except ValueError as exc:
                raise QAError(FailureClass.HARNESS, str(exc)) from exc
            if res.verdict or time.monotonic() > end:
                rec = {"kind": "anchor", "ok": res.verdict, "detail": res.reason} | res.as_dict()
                if not res.verdict:
                    rec["frame"] = self.keep(
                        f"anchor-miss-{spec['id'].replace('/', '-')}", {"anchor": res.as_dict()}
                    )
                return rec
            time.sleep(POLL_S)

    def check_contrast(self, spec: dict[str, Any]) -> dict[str, Any]:
        has_de_bound = "min_delta_e" in spec or "max_delta_e" in spec
        min_ratio = spec.get("min_ratio", None if has_de_bound else 4.5)
        res = check_contrast_probe(
            self.grab(),
            spec["fg"],
            spec["bg"],
            min_ratio=min_ratio,
            min_delta_e=spec.get("min_delta_e"),
            max_delta_e=spec.get("max_delta_e"),
            fg_hex=spec.get("fg_hex"),
            bg_hex=spec.get("bg_hex"),
            fg_token=spec.get("fg_token"),
            bg_token=spec.get("bg_token"),
            tokens=self.tokens,
            size=int(spec.get("size", 3)),
            normalized=bool(spec.get("normalized", False)),
            name=spec.get("name"),
        )
        return {"kind": "contrast_probe", "ok": res.ok, "detail": res.reason} | res.as_dict()

    def drive(self, cmd: list[str]) -> str:
        """Agentic driver loop. Returns how the driver ended: done, give_up or limit."""
        agent_dir = self.engine.work / "agent"
        frames = self.bundle.root / "frames"
        frames.mkdir(exist_ok=True)
        pointer: tuple[float, float] | None = None
        history: list[dict[str, Any]] = []
        refusal: str | None = None
        malformed = 0
        turn = 0
        while True:
            turn += 1
            if time.monotonic() > self.deadline or self.actions >= self.scenario.max_actions:
                return "limit"
            img = self.grab()
            src = self.frame_path.with_name("frame-h0.png")
            agent_dir.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, frames / f"{turn:04d}.png")
            shutil.copyfile(src, agent_dir / "frame.png")
            payload = {
                "schema": DRIVER_IN,
                "run_id": self.bundle.run["run_id"],
                "turn": turn,
                "instruction": self.scenario.instruction,
                "frame": {
                    "path": str(agent_dir / "frame.png"),
                    "w": int(img.shape[1]),
                    "h": int(img.shape[0]),
                    "sha256": frame_sha256(src),
                },
                "pointer": {"x": pointer[0], "y": pointer[1]} if pointer else None,
                "refusal": refusal,
                "history": history[-HISTORY_MAX:],
                "budget": {
                    "actions_left": self.scenario.max_actions - self.actions,
                    "seconds_left": round(self.deadline - time.monotonic(), 1),
                    "malformed_left": self.scenario.max_malformed - malformed,
                },
            }
            reply = run_adapter(
                cmd,
                payload,
                agent_dir,
                self.hidden,
                sandbox=self.opts.sandbox,
                masked=_masked(self.ssh_key, self.hidden),
            )
            reason = reply.error or validate_driver_reply(reply.data or {}, pointer)
            self.bundle.action(
                "driver", turn=turn, reply=reply.data, refusal=reason, stderr=reply.stderr[-400:]
            )
            if reason:
                malformed += 1
                refusal = reason
                if malformed >= self.scenario.max_malformed:
                    raise QAError(
                        FailureClass.DRIVER, f"{malformed} malformed driver replies in a row: {reason}"
                    )
                continue
            malformed, refusal = 0, None
            data = reply.data or {}
            if "end" in data:
                return str(data["end"])
            action = data["action"]
            pointer = self.apply_action(action, pointer)
            history.append({"turn": turn, "action": action, "outcome": "ok"})

    def apply_action(
        self, a: dict[str, Any], pointer: tuple[float, float] | None
    ) -> tuple[float, float] | None:
        kind = a["type"]
        if kind == "wait":
            time.sleep(float(a["ms"]) / 1000)
            return pointer
        self.count_action()
        if kind == "key":
            self.engine.key(a["chord"])
        elif kind == "type":
            self.engine.type_text(a["text"])
        elif kind == "move":
            pointer = (float(a["x"]), float(a["y"]))
            self.engine.pointer(pointer[0], pointer[1])
        elif kind == "click" and pointer is not None:
            self.engine.pointer(pointer[0], pointer[1], click=a.get("button", "left"))
        elif kind == "scroll":
            self.engine.scroll(int(a["ticks"]))
        return pointer

    def proof(self) -> list[dict[str, Any]]:
        out = []
        for i, chk in enumerate(self.scenario.proof):
            kind = next(k for k in chk if k != "note")
            rec = self.check(kind, chk[kind], f"proof {i}")
            rec["note"] = chk.get("note")
            out.append(rec)
        for i, spec in enumerate(self.scenario.contrast_probes):
            rec = self.check("contrast_probe", spec, f"contrast_probes {i}")
            rec["note"] = spec.get("name")
            out.append(rec)
        return out

    def shell_alive(self) -> bool | None:
        """True/False from the guest; None when the probe transport failed (unknown)."""
        rc = self.engine.probe("pgrep -x qs || pgrep -x quickshell").rc
        if rc == SSH_FAILED:
            return None
        return rc == 0


def _q(s: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9._-]+", s):
        raise QAError(FailureClass.HARNESS, f"unsafe setup identifier {s!r}")
    return s


def _motion_profile_command(profile: str) -> str:
    if profile not in ("expressive", "balanced", "performance", "reduced"):
        raise QAError(FailureClass.HARNESS, f"unsupported motion_profile {profile!r}")
    reduced = "True" if profile == "reduced" else "False"
    py = (
        "import json,os,pathlib; "
        "base=os.environ.get('XDG_CONFIG_HOME',os.path.expanduser('~/.config')); "
        "cfg=pathlib.Path(base)/'hornero'/'shell.json'; "
        "cfg.parent.mkdir(parents=True,exist_ok=True); "
        "d=json.loads(cfg.read_text(encoding='utf-8')) if cfg.exists() else {}; "
        "app=d.setdefault('appearance',{}); "
        f"app['motionProfile']={profile!r}; "
        f"app['reducedMotion']={reduced}; "
        "tmp=cfg.with_suffix('.json.tmp'); "
        "tmp.write_text(json.dumps(d,indent=2)+'\\n',encoding='utf-8'); "
        "os.replace(tmp,cfg)"
    )
    return f"python3 -c {shlex.quote(py)}"


def _resolution_sync_command(compositor: str, width: int, height: int) -> str:
    if width <= 0 or height <= 0:
        raise QAError(FailureClass.HARNESS, f"invalid resolution {width}x{height}")
    if compositor == "niri":
        return (
            'out=$(niri msg --json outputs | jq -r \'if type == "object" then (keys[0] // "Virtual-1") '
            'else (.[0].name // "Virtual-1") end\') && '
            f'niri msg output "$out" mode {width}x{height}'
        )
    return (
        f'hyprctl eval \'hl.monitor({{ output = "Virtual-1", mode = "{width}x{height}@60", '
        'position = "0x0", scale = 1 })\''
    )


def _markers(serial: str) -> list[str]:
    return [ln.strip() for ln in serial.splitlines() if ln.strip().startswith("HORNERO-")]


def _dig(data: Any, path: str) -> Any:
    for part in path.split("."):
        if isinstance(data, list):
            data = data[int(part)]
        elif isinstance(data, dict):
            data = data[part]
        else:
            raise KeyError(part)
    return data


_NUMERIC_BUDGETS: dict[str, tuple[str, ...]] = {
    "max_rss_kb": ("rss_kb",),
    "max_cold_start_ms": ("cold_start_ms", "startup_ready_ms"),
    "max_cpu_percent": ("cpu_percent",),
    "max_ipc_ms": ("ipc_ms",),
}


def _extract_numeric_metric(doc: Any, keys: tuple[str, ...]) -> Any:
    """Resolve a numeric metric key from a top-level dict or samples[0]."""
    if not isinstance(doc, dict):
        return None
    for key in keys:
        if key in doc and doc[key] != "":
            return doc[key]
    samples = doc.get("samples")
    if isinstance(samples, list) and samples and isinstance(samples[0], dict):
        for key in keys:
            if key in samples[0] and samples[0][key] != "":
                return samples[0][key]
    return None


def _probe_ok(spec: dict[str, Any], r: ProbeResult) -> tuple[bool, str]:
    """Apply the probe's matchers to stdout, or to the value at `json` path."""
    out = r.stdout
    subject = "stdout"
    parsed_json: Any = None
    checks = {
        k: spec[k] for k in ("equals", "contains", "matches", "not_contains", *_NUMERIC_BUDGETS) if k in spec
    }
    needs_json = "json" in spec or any(k in _NUMERIC_BUDGETS for k in checks)
    if needs_json and r.rc != 0:
        detail = (r.stderr or r.stdout).strip()[-200:]
        return False, f"rc={r.rc}" + (f": {detail}" if detail else "")
    if "json" in spec:
        try:
            parsed_json = json.loads(out)
            got = _dig(parsed_json, spec["json"])
        except (ValueError, KeyError, IndexError) as exc:
            return False, f"json path {spec['json']!r}: {exc!r}"
        out = got if isinstance(got, str) else json.dumps(got)
        subject = spec["json"]
    elif any(k in _NUMERIC_BUDGETS for k in checks):
        with contextlib.suppress(ValueError):
            parsed_json = json.loads(r.stdout)
    if not checks:
        if "json" in spec:
            return True, f"{subject}={out!r}"
        return r.rc == 0, f"rc={r.rc}"
    for k, want in checks.items():
        if k == "equals" and out != want:
            return False, f"{subject} {out[-120:]!r} != {want!r}"
        if k == "contains" and want not in out:
            return False, f"{subject} lacks {want!r}"
        if k == "not_contains" and want in out:
            return False, f"{subject} contains {want!r}"
        if k == "matches" and not re.search(want, out, re.M):
            return False, f"{subject} {out[-120:]!r} does not match /{want}/"
        if k in _NUMERIC_BUDGETS:
            metric_keys = _NUMERIC_BUDGETS[k]
            raw_val: Any = out
            if "json" not in spec:
                extracted = _extract_numeric_metric(parsed_json, metric_keys)
                if extracted is not None:
                    raw_val = extracted
            try:
                actual = float(raw_val)
            except (TypeError, ValueError):
                return False, f"{metric_keys[0]} {raw_val!r} is not numeric"
            if actual > float(want):
                return False, f"{metric_keys[0]} {actual:g} exceeds budget {float(want):g}"
    return True, "ok"


def _environment(scenario: Scenario, image: Path) -> dict[str, Any]:
    try:
        qemu = subprocess.run(
            ["qemu-system-x86_64", "--version"], capture_output=True, text=True, check=False, timeout=10
        )
        qemu_version = qemu.stdout.splitlines()[0] if qemu.stdout else "unknown"
    except (OSError, subprocess.TimeoutExpired):
        qemu_version = "unknown"
    return {
        "engine": "native",
        "compositor": str(read_image_info(image).get("compositor", "hyprland")),
        "hornero_qa": __version__,
        "host_kernel": platform.release(),
        "qemu": qemu_version,
        "image": image.resolve().name,
        "outputs": scenario.outputs,
        "resolution": "x".join(map(str, scenario.resolution)),
    }


def _decide(driver_end: str | None, failed: list[dict[str, Any]]) -> tuple[Verdict, FailureClass | None, str]:
    """AGENTIC.md precedence: a failed deterministic proof (rule 2) outranks
    a driver that stopped short (rule 3), so a product regression is never
    hidden behind a `driver` class when both fire."""
    if failed:
        return (
            Verdict.FAIL,
            FailureClass.PRODUCT,
            "; ".join(f"{r['where']}: {r['detail']}" for r in failed),
        )
    if driver_end in ("give_up", "limit"):
        # Precedence 3: the driver stopped short; a reviewer may still
        # show a product cause with evidence.
        return Verdict.FAIL, FailureClass.DRIVER, f"driver ended {driver_end}"
    return Verdict.PASS, None, "all proof checks passed"


def run_once(
    state: QAState,
    scenario: Scenario,
    opts: RunOptions,
    attempt: int = 1,
    image_sha256: str | None = None,
) -> dict[str, Any]:
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    run_id = f"{stamp}-{scenario.id.replace('/', '-')}-{attempt}"
    actual_image_sha256 = image_sha256 or _sha256_file(opts.image)
    info = read_image_info(opts.image)
    meta = {
        "scenario": scenario.id,
        "covers": scenario.covers,
        "instruction": scenario.instruction,
        "attempt": attempt,
        "image_sha256": actual_image_sha256,
        "product": info.get("product", {}),
        "image": info,
        "environment": _environment(scenario, opts.image),
    }
    state.ensure()
    bundle = Bundle.create(state.runs_dir, run_id, meta, scenario.text)
    engine = NativeEngine(
        state,
        opts.image,
        bundle.root,
        scenario.outputs,
        scenario.resolution,
        mem_mb=opts.mem_mb,
        compositor=str(info.get("compositor", "hyprland")),
    )
    att = _Attempt(
        scenario,
        engine,
        bundle,
        opts,
        frame_path=engine.work / "frame.png",
        hidden=state.root,
        ssh_key=state.ssh_key,
    )
    verdict, cls, reason = Verdict.PASS, None, "all proof checks passed"
    driver_end: str | None = None
    recording_state: dict[str, Any] | None = None
    try:
        att.boot()
        att.deadline = time.monotonic() + scenario.wall_s
        att.setup()
        att.load_tokens()
        recording_state = att.start_recording()
        if opts.driver:
            driver_end = att.drive(opts.driver)
        else:
            att.steps()
        failed = [r for r in att.proof() if not r["ok"]]
        verdict, cls, reason = _decide(driver_end, failed)
    except QAError as exc:
        verdict = (
            Verdict.INCONCLUSIVE
            if exc.cls not in (FailureClass.PRODUCT, FailureClass.PRODUCT_CRASH)
            else Verdict.FAIL
        )
        cls, reason = exc.cls, str(exc)
    except Exception as exc:  # the harness itself broke: never blame the product
        verdict, cls, reason = Verdict.INCONCLUSIVE, FailureClass.HARNESS, f"{type(exc).__name__}: {exc}"
    finally:
        policy = scenario.artifacts
        if engine.alive():
            try:
                if recording_state is not None:
                    att.stop_recording(recording_state)
                # Only a definite "not running" blames the product; an SSH
                # transport failure is unknown and must not become a crash.
                if cls in (None, FailureClass.PRODUCT) and att.shell_alive() is False:
                    verdict, cls = Verdict.FAIL, FailureClass.PRODUCT_CRASH
                    reason = "shell process died during the run; " + reason
                if verdict != Verdict.PASS or policy.get("screenshots", "always") == "always":
                    att.keep("final")
                if verdict != Verdict.PASS or policy.get("logs", "always") == "always":
                    engine.collect_logs()
            except Exception as exc:  # evidence collection must not mask the verdict
                bundle.action("evidence_error", error=f"{type(exc).__name__}: {exc}")
        engine.stop()
    review_note: dict[str, Any] | None = None
    if opts.reviewer:
        verdict, cls, review_note = _review(state, opts, scenario, bundle, verdict, cls, reason, driver_end)
    result = bundle.finish(
        {
            "verdict": str(verdict),
            "class": str(cls) if cls else None,
            "regression": is_regression(cls),
            "reason": reason,
            "actions": att.actions,
            "driver_end": driver_end,
            "review": review_note,
        }
    )
    write_report(bundle.root)
    return result | {"bundle": str(bundle.root)}


def _review(
    state: QAState,
    opts: RunOptions,
    scenario: Scenario,
    bundle: Bundle,
    verdict: Verdict,
    cls: FailureClass | None,
    reason: str,
    driver_end: str | None,
) -> tuple[Verdict, FailureClass | None, dict[str, Any]]:
    """Run the reviewer adapter; the harness applies precedence (agentic.apply_review)."""
    assert opts.reviewer is not None
    root = bundle.root
    shots = sorted((root / "screenshots").glob("*.png"))
    payload = {
        "schema": REVIEW_IN,
        "scenario": {"id": scenario.id, "instruction": scenario.instruction, "proof": scenario.proof},
        "assertions": bundle.assertions,
        "trace": str(root / "actions.jsonl"),
        "frames": {
            "final": str(shots[-1]) if shots else None,
            "screenshots": [str(s) for s in shots],
            "driver_turns": [str(f) for f in sorted((root / "frames").glob("*.png"))],
        },
        "driver": {"end": driver_end},
        "deterministic": {"verdict": str(verdict), "class": str(cls) if cls else None, "reason": reason},
        "taxonomy": [c.value for c in FailureClass],
    }
    review_dir = state.work_dir / f"review-{root.name}"
    reply = run_adapter(
        opts.reviewer,
        payload,
        review_dir,
        state.root,
        sandbox=opts.sandbox,
        extra_ro=[root],
        masked=_masked(state.ssh_key, state.root),
    )
    shutil.rmtree(review_dir, ignore_errors=True)
    problem = reply.error or validate_review(reply.data or {})
    if problem:
        note: dict[str, Any] = {"status": "invalid", "problem": problem, "stderr": reply.stderr[-400:]}
        (root / "review.json").write_text(json.dumps(note, indent=2) + "\n", encoding="utf-8")
        return verdict, cls, note
    data = reply.data or {}
    new_verdict, new_cls, needs_review, why = apply_review(verdict, cls, driver_end, data)
    note = {"status": "applied", "review": data, "effect": why, "needs_review": needs_review}
    (root / "review.json").write_text(json.dumps(note, indent=2) + "\n", encoding="utf-8")
    return new_verdict, new_cls, note


def run(state: QAState, scenario: Scenario, opts: RunOptions) -> dict[str, Any]:
    image_sha256 = _sha256_file(opts.image)
    results = [run_once(state, scenario, opts, i + 1, image_sha256) for i in range(opts.repeat)]
    passed = sum(r["verdict"] == "pass" for r in results)
    return {
        "scenario": scenario.id,
        "attempts": len(results),
        "passed": passed,
        "flaky": 0 < passed < len(results),
        "results": results,
    }
