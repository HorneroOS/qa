"""hornero-qa: system-level graphical acceptance for Hornero OS."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from hornero_qa import __version__
from hornero_qa.engines.native import read_image_info
from hornero_qa.evidence import (
    DEFAULT_R2_PUBLIC_BASE,
    ArtifactStorage,
    EvidenceStorageError,
    LocalMirrorStorage,
    R2Config,
    R2Storage,
    build_artifact_digests,
    fetch_bundle_artifacts,
    load_bundle,
    offload_bundle,
    write_artifact_digests,
)
from hornero_qa.gaming_gate import evaluate as evaluate_gaming_gate
from hornero_qa.matrix import generate_matrix, resolve_repo_path, stale_scenarios, staleness_report
from hornero_qa.scenario import ScenarioError, discover, load, resolve
from hornero_qa.state import QAState
from hornero_qa.studio_gate import StudioGateError, run_bundle_digest
from hornero_qa.studio_gate import evaluate as evaluate_studio_gate

EXIT_OK, EXIT_FAIL, EXIT_INCONCLUSIVE, EXIT_USAGE = 0, 1, 2, 64


def _doctor(state: QAState, _: argparse.Namespace) -> int:
    checks: list[tuple[str, bool, str]] = []
    for tool in ("qemu-system-x86_64", "qemu-img", "systemd-run", "ssh", "scp"):
        path = shutil.which(tool)
        checks.append((tool, path is not None, path or "not on PATH"))
    kvm = Path("/dev/kvm")
    checks.append(("/dev/kvm", kvm.exists() and os.access(kvm, os.R_OK | os.W_OK), "read/write access"))
    checks.append(("state dir", True, str(state.root)))
    checks.append(("ssh key", state.ssh_key.exists(), str(state.ssh_key)))
    img = state.current_image()
    info = read_image_info(img) if img.exists() else {}
    checks.append(("current image", img.exists(), f"{img} -> {json.dumps(info.get('product', {}))}"))
    for name, ok, detail in checks:
        print(f"{'ok ' if ok else 'ERR'}  {name:<20} {detail}")
    return EXIT_OK if all(ok for _, ok, _ in checks) else EXIT_FAIL


def _list(_: QAState, args: argparse.Namespace) -> int:
    for path in discover():
        sc = load(path)
        covers = f"  [{', '.join(sc.covers)}]" if sc.covers else ""
        print(f"{sc.id}{covers}" if not args.verbose else f"{sc.id}{covers}\n    {sc.purpose}")
    return EXIT_OK


def _validate(_: QAState, args: argparse.Namespace) -> int:
    from hornero_qa.runner import ANCHORS_DIR

    paths = [Path(p) for p in args.paths] or discover()
    errors = 0
    for path in paths:
        try:
            sc = load(path)
        except ScenarioError as exc:
            print(f"ERR {exc}")
            errors += 1
            continue
        scenario_errors = 0
        for item in sc.steps + sc.proof:
            if "anchor" in item and not (ANCHORS_DIR / f"{item['anchor']['id']}.json").exists():
                print(
                    f"ERR {path}: anchor {item['anchor']['id']!r} has no anchors/{item['anchor']['id']}.json"
                )
                scenario_errors += 1
        errors += scenario_errors
        if not scenario_errors:
            print(f"ok  {sc.id}")
    return EXIT_OK if errors == 0 else EXIT_FAIL


def _check(state: QAState, _: argparse.Namespace) -> int:
    # Share the standalone commands' defaults, including the tracked runs directory.
    parser = build_parser()
    if _validate(state, parser.parse_args(["validate"])) != EXIT_OK:
        return EXIT_FAIL
    if _matrix(state, parser.parse_args(["matrix", "--check"])) != EXIT_OK:
        return EXIT_FAIL
    guard = Path(__file__).resolve().parents[2] / "scripts/check-evidence-bloat.py"
    return subprocess.run([sys.executable, str(guard)], check=False).returncode


def _run(state: QAState, args: argparse.Namespace) -> int:
    from hornero_qa.agentic import resolve_adapter_cmd
    from hornero_qa.runner import RunOptions, run

    image = Path(args.image) if args.image else state.current_image()
    if not image.exists():
        print(f"no ready image at {image}; see docs/IMAGES.md", file=sys.stderr)
        return EXIT_INCONCLUSIVE
    summaries = []
    for name in args.scenarios:
        sc = load(resolve(name))
        opts = RunOptions(
            image=image,
            repeat=args.repeat,
            mem_mb=args.mem_mb,
            driver=resolve_adapter_cmd(shlex.split(args.driver)) if args.driver else None,
            reviewer=resolve_adapter_cmd(shlex.split(args.reviewer)) if args.reviewer else None,
        )
        summary = run(state, sc, opts)
        summaries.append(summary)
        for r in summary["results"]:
            cls = r["class"] or "-"
            print(f"{r['verdict'].upper():<13} {sc.id}  class={cls}  {r['wall_s']}s  {r['bundle']}")
            if r["verdict"] != "pass":
                print(f"              {r['reason']}")
        if summary["flaky"]:
            print(f"FLAKY         {sc.id}: {summary['passed']}/{summary['attempts']} passed")
    if args.json:
        print(json.dumps(summaries, indent=2))
    verdicts = {r["verdict"] for s in summaries for r in s["results"]}
    if "fail" in verdicts:
        return EXIT_FAIL
    return EXIT_INCONCLUSIVE if verdicts - {"pass"} else EXIT_OK


def _inspect(_: QAState, args: argparse.Namespace) -> int:
    b = load_bundle(Path(args.bundle))
    if b["run"] is None:
        print(f"{args.bundle}: not an evidence bundle", file=sys.stderr)
        return EXIT_USAGE
    print(json.dumps({k: b[k] for k in ("run", "result", "assertions", "screenshots")}, indent=2))
    return EXIT_OK


def _report(_: QAState, args: argparse.Namespace) -> int:
    from hornero_qa.report import write_report

    print(write_report(Path(args.bundle)))
    return EXIT_OK


def _parse_time(value: str | None) -> datetime | None:
    if value is None:
        return None
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError(f"timestamp must include a timezone: {value!r}")
    return parsed.astimezone(UTC)


def _import(_: QAState, args: argparse.Namespace) -> int:
    from hornero_qa.importer import EvidenceImportError, ImportRequest, import_evidence

    product: dict[str, str] = {"iso": args.iso, "iso_sha256": args.iso_sha256}
    for item in args.product:
        if "=" not in item or not item.split("=", 1)[0]:
            print(f"hornero-qa: --product expects KEY=VALUE, got {item!r}", file=sys.stderr)
            return EXIT_USAGE
        key, value = item.split("=", 1)
        if key in product:
            print(f"hornero-qa: --product must not override reserved key {key!r}", file=sys.stderr)
            return EXIT_USAGE
        product[key] = value
    repo_root = Path(__file__).resolve().parents[2]
    from hornero_qa.scenario import SCENARIO_DIR

    scenario_path = resolve(args.scenario)
    if not scenario_path.resolve().is_relative_to(SCENARIO_DIR.resolve()):
        print(
            f"hornero-qa: --scenario must be a registered scenario under scenarios/, got {args.scenario!r}",
            file=sys.stderr,
        )
        return EXIT_USAGE
    try:
        bundle = import_evidence(
            ImportRequest(
                source=Path(args.source),
                scenario=load(scenario_path),
                failure_class=args.failure_class,
                verdict=args.verdict,
                reason=args.reason,
                product=product,
                runs_dir=resolve_repo_path(repo_root, Path(args.runs_dir)),
                attempt=args.attempt,
                engine=args.engine,
                started=_parse_time(args.started),
                finished=_parse_time(args.finished),
            )
        )
    except (EvidenceImportError, ValueError) as exc:
        if isinstance(exc, ScenarioError):
            raise
        print(f"hornero-qa: {exc}", file=sys.stderr)
        return EXIT_USAGE
    print(bundle)
    return EXIT_OK


def _matrix(_: QAState, args: argparse.Namespace) -> int:
    from hornero_qa.matrix import MatrixError

    repo_root = Path(__file__).resolve().parents[2]
    if getattr(args, "stale_days", None) is not None:
        if args.check:
            print("hornero-qa: --stale-days cannot be combined with --check", file=sys.stderr)
            return EXIT_USAGE
        try:
            stale = stale_scenarios(
                repo_root,
                Path(args.runs_dir),
                max_age_days=args.stale_days,
                today=datetime.now(UTC).date(),
            )
            print(
                staleness_report(
                    repo_root,
                    Path(args.runs_dir),
                    max_age_days=args.stale_days,
                    today=datetime.now(UTC).date(),
                )
            )
        except MatrixError as exc:
            print(f"hornero-qa: {exc}", file=sys.stderr)
            return EXIT_FAIL
        return EXIT_FAIL if stale else EXIT_OK
    output_path = resolve_repo_path(repo_root, Path(args.output))
    try:
        generated = generate_matrix(
            repo_root=repo_root,
            runs_dir=Path(args.runs_dir),
        )
    except MatrixError as exc:
        print(f"hornero-qa: {exc}", file=sys.stderr)
        return EXIT_FAIL
    if args.check:
        if not output_path.exists() or output_path.read_text(encoding="utf-8") != generated:
            print(
                f"scenario matrix is stale: run `hornero-qa matrix --output {args.output}`", file=sys.stderr
            )
            return EXIT_FAIL
        print(f"scenario matrix is current: {output_path}")
        return EXIT_OK
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(generated, encoding="utf-8")
    print(output_path)
    return EXIT_OK


def _image(state: QAState, args: argparse.Namespace) -> int:
    from hornero_qa import image

    if args.image_cmd == "info":
        path = Path(args.path) if args.path else state.current_image()
        print(json.dumps(read_image_info(path), indent=2))
        return EXIT_OK
    if args.image_cmd == "adopt":
        product = dict(kv.split("=", 1) for kv in args.product)
        key = Path(args.ssh_key) if args.ssh_key else None
        print(image.adopt(state, Path(args.path), args.name, key, product))
        return EXIT_OK
    out = image.refresh(
        state,
        base=Path(args.base),
        shell_checkout=Path(args.shell),
        config_sha=args.config_sha,
        horneroctl=Path(args.horneroctl),
        name=args.name,
        compositor=args.compositor,
        mem_mb=args.mem_mb,
        cpus=args.cpus,
    )
    print(out)
    return EXIT_OK


def _anchor(_: QAState, args: argparse.Namespace) -> int:
    from hornero_qa.runner import ANCHORS_DIR
    from hornero_qa.vision import cut_anchor

    x, y, w, h = (int(v) for v in args.rect.split(","))
    prov = {"source": str(args.frame)}
    sidecar = Path(args.frame).with_suffix(".json")
    if sidecar.exists():
        meta = json.loads(sidecar.read_text(encoding="utf-8"))
        prov |= {k: meta[k] for k in ("run_id", "scenario", "product", "environment") if k in meta}
    print(cut_anchor(args.frame, ANCHORS_DIR, args.id, (x, y, w, h), args.tag, args.mode, provenance=prov))
    return EXIT_OK


def _media(_: QAState, args: argparse.Namespace) -> int:
    from hornero_qa.media import MediaError, export

    try:
        manifest = export([Path(b) for b in args.bundles], Path(args.out))
    except MediaError as exc:
        print(f"hornero-qa: {exc}", file=sys.stderr)
        return EXIT_FAIL
    for item in manifest["items"]:
        print(f"{item['file']}  {item['sha256'][:12]}  {item['run_id']}")
    return EXIT_OK


def _gate(
    state: QAState,
    args: argparse.Namespace,
    evaluate_gate: Callable[[Path, Path], dict[str, Any]],
) -> int:
    try:
        runs_dir = Path(args.runs_dir) if args.runs_dir else state.runs_dir
        if args.bundle_digest:
            print(run_bundle_digest(runs_dir, args.bundle_digest))
            return EXIT_OK
        report = evaluate_gate(Path(args.manifest), runs_dir)
    except StudioGateError as exc:
        print(f"hornero-qa: {exc}", file=sys.stderr)
        return EXIT_FAIL
    print(json.dumps(report, indent=2) if args.json else report["summary"])
    if not args.json:
        for item in report["items"]:
            if item["blocking_reasons"]:
                print(f"- {item['id']}: " + "; ".join(item["blocking_reasons"]))
    return EXIT_OK if report["eligible_for_owner_review"] else EXIT_FAIL


def _perf_motion(_: QAState, args: argparse.Namespace) -> int:
    from hornero_qa.perf_motion import (
        DEFAULT_CACHE,
        PerfBudgets,
        PerfMotionError,
        analyze_frames,
        analyze_video,
        evaluate,
        run_offscreen,
        sample_process,
    )

    out = Path(args.out) if args.out else DEFAULT_CACHE
    if args.perf_cmd == "sample-proc":
        report = sample_process(args.pid, seconds=args.seconds, interval=args.interval)
        print(json.dumps(report, indent=2))
        return EXIT_OK if report["alive"] else EXIT_INCONCLUSIVE
    if args.perf_cmd == "analyze-frames":
        frames = sorted(Path(args.frames).glob("*.png"))
        if len(frames) < 2:
            print(f"hornero-qa: need >=2 PNG frames under {args.frames}", file=sys.stderr)
            return EXIT_INCONCLUSIVE
        result = analyze_frames(frames)
        print(json.dumps(result, indent=2))
        return EXIT_OK if result["flicker_count"] == 0 else EXIT_FAIL
    if args.perf_cmd == "analyze-video":
        try:
            result = analyze_video(
                Path(args.video),
                fps=args.fps,
                work_dir=Path(args.work_dir) if args.work_dir else None,
            )
        except (PerfMotionError, ValueError) as exc:
            print(f"hornero-qa: {exc}", file=sys.stderr)
            return EXIT_INCONCLUSIVE
        encoded = json.dumps(result, indent=2)
        if args.out:
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(encoded + "\n", encoding="utf-8")
        print(encoded)
        return EXIT_OK if result["flicker_count"] == 0 else EXIT_FAIL
    if args.perf_cmd == "offscreen":
        report = run_offscreen(Path(args.shell), out, seconds=args.seconds)
        verdict = (
            evaluate(report, PerfBudgets())
            if report["verdict"] == "measured"
            else {"verdict": "inconclusive", "failures": [], "budgets": {}}
        )
        print(json.dumps({**report, "evaluation": verdict}, indent=2))
        return EXIT_OK if report["verdict"] == "measured" else EXIT_INCONCLUSIVE
    return EXIT_USAGE


def _visual_evidence(_: QAState, args: argparse.Namespace) -> int:
    from hornero_qa.visual_evidence import run_visual_evidence

    report = run_visual_evidence(Path(args.shell), Path(args.out))
    print(json.dumps(report, indent=2))
    return EXIT_OK if report["verdict"] == "pass" else EXIT_INCONCLUSIVE


def _showcase(_: QAState, args: argparse.Namespace) -> int:
    from hornero_qa.showcase import ShowcaseError, run_showcase

    if args.showcase_cmd != "run":
        return EXIT_USAGE
    if args.only and args.composition:
        print("hornero-qa: --only cannot be combined with --composition", file=sys.stderr)
        return EXIT_USAGE
    only_ids = [part.strip() for raw in args.only for part in raw.split(",") if part.strip()]
    if args.only and not only_ids:
        print("hornero-qa: --only requires at least one composition id", file=sys.stderr)
        return EXIT_USAGE
    try:
        manifest = run_showcase(
            Path(args.shell),
            Path(args.out),
            config_dir=Path(args.config) if args.config else None,
            plugins_dir=Path(args.plugins) if args.plugins else None,
            backend=args.backend,
            composition_ids=(only_ids or args.composition or None),
            preserve_existing=bool(only_ids),
            width=args.width,
            height=args.height,
            fps=args.fps,
            duration_s=args.duration,
        )
    except ShowcaseError as exc:
        print(f"hornero-qa: {exc}", file=sys.stderr)
        return EXIT_FAIL
    print(json.dumps(manifest, indent=2))
    return EXIT_OK


def _studio_gate(state: QAState, args: argparse.Namespace) -> int:
    return _gate(state, args, evaluate_studio_gate)


def _gaming_gate(state: QAState, args: argparse.Namespace) -> int:
    return _gate(state, args, evaluate_gaming_gate)


def _evidence(_: QAState, args: argparse.Namespace) -> int:
    bundle_root = Path(args.bundle)
    try:
        if args.evidence_cmd == "digests":
            manifest = build_artifact_digests(bundle_root, base_url=args.base_url)
            out = write_artifact_digests(bundle_root, manifest)
            print(out)
            return EXIT_OK
        storage: ArtifactStorage | None = None
        if getattr(args, "mirror_dir", None):
            storage = LocalMirrorStorage(Path(args.mirror_dir), base_url=args.base_url)
        elif args.evidence_cmd == "offload":
            storage = R2Storage(R2Config.from_env())
        if args.evidence_cmd == "offload":
            assert storage is not None
            manifest = offload_bundle(bundle_root, storage, prune_local=args.prune_local)
            print(json.dumps(manifest, indent=2))
            return EXIT_OK
        if args.evidence_cmd == "verify":
            resolved = fetch_bundle_artifacts(bundle_root, storage=storage, verify_sha256=True)
            print(f"verified {len(resolved)} artifact(s) for {bundle_root}")
            return EXIT_OK
    except EvidenceStorageError as exc:
        print(f"hornero-qa: {exc}", file=sys.stderr)
        return EXIT_FAIL
    return EXIT_USAGE


def _web(state: QAState, args: argparse.Namespace) -> int:
    from hornero_qa.web import DEFAULT_BASE, JOURNEY_DIR, discover_journeys, load_journey, run_journey

    if args.journeys:
        paths = []
        for j in args.journeys:
            cand = JOURNEY_DIR / f"{Path(j).name}.yaml"
            if not cand.exists():
                raise ScenarioError(f"no journey {j!r} (looked for {cand})")
            paths.append(cand)
    else:
        paths = discover_journeys()
    failed = False
    for path in paths:
        result = run_journey(state, load_journey(path), args.base or DEFAULT_BASE)
        print(f"{result['verdict'].upper():<13} {path.stem}  {result['bundle']}")
        if result["verdict"] != "pass":
            failed = True
            print(f"              {result['reason']}")
    return EXIT_FAIL if failed else EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="hornero-qa", description=__doc__)
    p.add_argument("--version", action="version", version=f"hornero-qa {__version__}")
    sub = p.add_subparsers(dest="cmd")

    sub.add_parser("doctor", help="check host prerequisites and the current ready image")
    s = sub.add_parser("list", help="list scenarios")
    s.add_argument("-v", "--verbose", action="store_true")
    s = sub.add_parser("validate", help="validate scenarios against the schema and anchors")
    s.add_argument("paths", nargs="*")

    sub.add_parser("check", help="check scenarios, matrix freshness and evidence bloat without a VM")

    s = sub.add_parser("run", help="run scenarios on the native engine")
    s.add_argument("scenarios", nargs="+", help="scenario ids (layouts/apply-cockpit-clear) or paths")
    s.add_argument("--image", help="ready image (default: state images/current.qcow2)")
    s.add_argument("--repeat", type=int, default=1, help="independent attempts per scenario (flakiness)")
    s.add_argument("--mem-mb", type=int, default=2048)
    s.add_argument("--json", action="store_true", help="print machine-readable summaries")
    s.add_argument("--driver", help="agentic driver adapter command (docs/AGENTIC.md); replaces the steps")
    s.add_argument("--reviewer", help="reviewer adapter command (docs/AGENTIC.md)")

    s = sub.add_parser("inspect", help="print an evidence bundle summary")
    s.add_argument("bundle")
    s = sub.add_parser("report", help="(re)generate a bundle's report.html")
    s.add_argument("bundle")

    s = sub.add_parser(
        "import",
        help="import one manual evidence directory (RESULT.md + PNGs) as a tracked run bundle",
    )
    s.add_argument("source", help="local evidence directory containing RESULT.md and *.png screenshots")
    s.add_argument("--scenario", required=True, help="scenario id under scenarios/ (validated)")
    s.add_argument(
        "--verdict",
        required=True,
        choices=["pass", "fail", "inconclusive"],
        help="explicit operator verdict; never inferred from RESULT.md prose",
    )
    s.add_argument("--reason", required=True, help="why this verdict, recorded in result.json")
    s.add_argument(
        "--failure-class",
        choices=[
            "product",
            "product_crash",
            "driver",
            "harness",
            "provisioning",
            "boot",
            "timeout",
            "inconclusive",
        ],
        help="explicit failure class for a fail verdict; never derived from the verdict alone",
    )
    s.add_argument("--iso", required=True, help="ISO file name the manual run installed")
    s.add_argument("--iso-sha256", required=True, help="full SHA-256 of that ISO")
    s.add_argument("--product", action="append", default=[], metavar="KEY=VALUE", help="extra provenance")
    s.add_argument("--runs-dir", default="docs/evidence/runs", help="tracked run bundles directory")
    s.add_argument("--attempt", type=int, default=1)
    s.add_argument("--engine", default="manual", help="how the manual run was executed")
    s.add_argument("--started", help="run start (ISO, with timezone; default: earliest screenshot mtime)")
    s.add_argument("--finished", help="run end (ISO, with timezone; default: latest screenshot mtime)")

    s = sub.add_parser("matrix", help="generate or check the scenario execution matrix")
    s.add_argument("--runs-dir", default="docs/evidence/runs", help="tracked run bundles to include")
    s.add_argument("--output", default="docs/SCENARIO-MATRIX.md")
    s.add_argument("--check", action="store_true", help="fail if the checked-in matrix is stale")
    s.add_argument(
        "--stale-days",
        type=int,
        default=None,
        metavar="N",
        help="report keep lanes with no tracked execution in the last N days; fail if any (docs/CADENCE.md)",
    )

    s = sub.add_parser("image", help="ready images")
    isub = s.add_subparsers(dest="image_cmd", required=True)
    i = isub.add_parser("info", help="show image provenance")
    i.add_argument("path", nargs="?")
    i = isub.add_parser("adopt", help="register an existing image (symlink) with declared provenance")
    i.add_argument("path")
    i.add_argument("--name", required=True)
    i.add_argument("--ssh-key")
    i.add_argument("--product", action="append", default=[], metavar="KEY=VALUE")
    i = isub.add_parser("refresh", help="compose shell+config+horneroctl at exact SHAs into a new image")
    i.add_argument("--base", required=True, help="provisioned base image (never modified)")
    i.add_argument("--shell", required=True, help="clean HorneroOS/shell checkout at the SHA under test")
    i.add_argument("--config-sha", required=True)
    i.add_argument("--horneroctl", required=True, help="horneroctl binary to install")
    i.add_argument("--name", required=True)
    i.add_argument("--compositor", choices=["hyprland", "niri"], default="hyprland")
    i.add_argument("--mem-mb", type=int, default=4096, help="builder guest memory (1024..8192 MiB)")
    i.add_argument("--cpus", type=int, default=4, help="builder guest CPUs (1..8)")

    s = sub.add_parser("anchor", help="visual anchors")
    asub = s.add_subparsers(dest="anchor_cmd", required=True)
    a = asub.add_parser("cut", help="cut an anchor from a certified screenshot")
    a.add_argument("frame")
    a.add_argument("--id", required=True, help="anchor id, e.g. launcher/search-field")
    a.add_argument("--rect", required=True, help="x,y,w,h in pixels")
    a.add_argument("--tag", action="append", default=[])
    a.add_argument("--mode", choices=["structure", "pixel"], default="structure")

    s = sub.add_parser("evidence", help="content-addressed artifact manifests and R2/mirror offloading")
    esub = s.add_subparsers(dest="evidence_cmd", required=True)
    ed = esub.add_parser("digests", help="write artifact_digests.json for a bundle without uploading")
    ed.add_argument("bundle")
    ed.add_argument("--base-url", default=DEFAULT_R2_PUBLIC_BASE)
    eo = esub.add_parser("offload", help="upload bundle artifacts to R2 (or --mirror-dir) and write digests")
    eo.add_argument("bundle")
    eo.add_argument("--mirror-dir", help="local object-storage mirror directory instead of R2")
    eo.add_argument("--base-url", default=DEFAULT_R2_PUBLIC_BASE)
    eo.add_argument("--prune-local", action="store_true", help="delete local binary blobs after upload")
    ev = esub.add_parser("verify", help="verify/fetch bundle artifacts against artifact_digests.json")
    ev.add_argument("bundle")
    ev.add_argument("--mirror-dir", help="local object-storage mirror directory")
    ev.add_argument("--base-url", default=DEFAULT_R2_PUBLIC_BASE)

    s = sub.add_parser("web", help="browser journeys and product-truth checks for the public site")
    s.add_argument("journeys", nargs="*", help="journey names under web/journeys (default: all)")
    s.add_argument("--base", help="site origin (default: the published site)")

    s = sub.add_parser("media", help="product media from certified runs")
    msub = s.add_subparsers(dest="media_cmd", required=True)
    m = msub.add_parser("export", help="export `media` screenshots of passing runs with provenance")
    m.add_argument("bundles", nargs="+")
    m.add_argument("--out", required=True)

    s = sub.add_parser("perf-motion", help="M3 perf/motion harness (offscreen + frame analysis)")
    psub = s.add_subparsers(dest="perf_cmd", required=True)
    pp = psub.add_parser("sample-proc", help="sample one PID (CPU/RSS) from /proc")
    pp.add_argument("--pid", type=int, required=True)
    pp.add_argument("--seconds", type=float, default=3.0)
    pp.add_argument("--interval", type=float, default=0.25)
    pp.add_argument("--out")
    pp = psub.add_parser("analyze-frames", help="anti-flicker analysis of a PNG frame series")
    pp.add_argument("--frames", required=True, help="directory of ordered *.png frames")
    pp.add_argument("--out")
    pp = psub.add_parser("analyze-video", help="extract PNG frames from a video and analyze for flicker")
    pp.add_argument("video", help="path to recorded video file")
    pp.add_argument("--fps", type=float, default=15.0, help="frame extraction rate (default: 15.0)")
    pp.add_argument("--work-dir", help="optional directory for extracted frame PNGs")
    pp.add_argument("--out", help="optional path to write JSON analysis")
    pp = psub.add_parser("offscreen", help="run qs offscreen (isolated env) and sample it")
    pp.add_argument("--shell", required=True, help="path to shell.qml of the shell checkout under test")
    pp.add_argument("--seconds", type=float, default=8.0)
    pp.add_argument("--out", help="artifact dir (default ~/.cache/hornero-qa-perf)")

    s = sub.add_parser("visual-evidence", help="offscreen visual evidence PNG captures (no hardware claims)")
    vsub = s.add_subparsers(dest="visual_cmd", required=True)
    v = vsub.add_parser("run", help="render shell scenes offscreen via the shell harness")
    v.add_argument("--shell", required=True, help="path to HorneroOS/shell checkout (read-only)")
    v.add_argument("--out", required=True, help="output dir for PNGs + visual-evidence.json")

    s = sub.add_parser("showcase", help="capture Shell 2.0.0 6-composition showcase media + manifest")
    scsub = s.add_subparsers(dest="showcase_cmd", required=True)
    sc = scsub.add_parser("run", help="capture showcase PNGs, MP4/WebM clips, and manifest.json")
    sc.add_argument("--shell", required=True, help="path to HorneroOS/shell checkout (read-only)")
    sc.add_argument("--config", help="optional path to HorneroOS/config checkout (themes + wallpapers)")
    sc.add_argument("--plugins", help="optional path to HorneroOS/plugins checkout")
    sc.add_argument("--out", required=True, help="output directory for showcase media and manifest.json")
    sc.add_argument(
        "--backend",
        choices=["auto", "hyprland-headless", "offscreen"],
        default="auto",
        help="capture backend (auto: prefers headless Hyprland, falls back honestly to offscreen)",
    )
    sc.add_argument(
        "--composition",
        action="append",
        default=[],
        help="optional composition id to capture (repeatable; defaults to all 6)",
    )
    sc.add_argument(
        "--only",
        action="append",
        default=[],
        help=(
            "regenerate only the specified composition id(s) (repeatable or comma-separated) "
            "while preserving existing entries in manifest.json"
        ),
    )
    sc.add_argument("--width", type=int, default=1920)
    sc.add_argument("--height", type=int, default=1080)
    sc.add_argument("--fps", type=int, default=15)
    sc.add_argument("--duration", type=float, default=2.0)

    s = sub.add_parser(
        "studio-gate",
        help="check the Studio evidence matrix without changing edition maturity",
    )
    s.add_argument("--manifest", default="docs/studio-acceptance.yaml")
    s.add_argument("--runs-dir", help="evidence bundles directory (default: QA state runs)")
    s.add_argument(
        "--bundle-digest",
        metavar="RUN_ID",
        help="print the SHA256 to pin for an archived evidence bundle",
    )
    s.add_argument("--json", action="store_true", help="print machine-readable gate results")

    s = sub.add_parser(
        "gaming-gate",
        help="check the Gaming evidence matrix without changing edition maturity",
    )
    s.add_argument("--manifest", default="docs/gaming-acceptance.yaml")
    s.add_argument("--runs-dir", help="evidence bundles directory (default: QA state runs)")
    s.add_argument(
        "--bundle-digest",
        metavar="RUN_ID",
        help="print the SHA256 to pin for an archived evidence bundle",
    )
    s.add_argument("--json", action="store_true", help="print machine-readable gate results")
    return p


COMMANDS = {
    "doctor": _doctor,
    "list": _list,
    "validate": _validate,
    "check": _check,
    "run": _run,
    "inspect": _inspect,
    "report": _report,
    "import": _import,
    "matrix": _matrix,
    "image": _image,
    "anchor": _anchor,
    "media": _media,
    "studio-gate": _studio_gate,
    "gaming-gate": _gaming_gate,
    "perf-motion": _perf_motion,
    "showcase": _showcase,
    "visual-evidence": _visual_evidence,
    "evidence": _evidence,
    "web": _web,
}


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.cmd:
        parser.print_help()
        return EXIT_OK
    try:
        return COMMANDS[args.cmd](QAState.default(), args)
    except (ScenarioError, StudioGateError) as exc:
        print(f"hornero-qa: {exc}", file=sys.stderr)
        return EXIT_USAGE
