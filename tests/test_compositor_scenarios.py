"""Validation of experimental compositor scenarios against config, shell, hornero, and matrix."""

from __future__ import annotations

import configparser
import re
import subprocess
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

import pytest
import yaml

from hornero_qa.keys import parse_key
from hornero_qa.matrix import generate_matrix
from hornero_qa.runner import _COMPOSITOR_PROCESS_PROBES
from hornero_qa.scenario import REPO_ROOT, Scenario, load

HORNERO_ORG_ROOT = REPO_ROOT.parent
CONFIG_REPO = HORNERO_ORG_ROOT / "config"
SHELL_REPO = HORNERO_ORG_ROOT / "shell"
HORNERO_REPO = HORNERO_ORG_ROOT / "hornero"


@dataclass(frozen=True)
class ExperimentalContract:
    scenario_compositor: str
    backend_id: str
    config_slug: str
    session_exec: str
    session_tryexec: str
    desktop_name: str
    shell_backend_file: str
    supports_workspace_switch: bool
    required_capabilities: tuple[str, ...]
    forbidden_capabilities: tuple[str, ...]


EXPERIMENTAL_CONTRACTS: tuple[ExperimentalContract, ...] = (
    ExperimentalContract(
        scenario_compositor="sway",
        backend_id="sway",
        config_slug="sway",
        session_exec="sway",
        session_tryexec="sway",
        desktop_name="sway",
        shell_backend_file="I3Backend.qml",
        supports_workspace_switch=True,
        required_capabilities=("workspaces: connected", "workspaceFocus: connected", "dpms: connected"),
        forbidden_capabilities=("windowGeometry: false", "windowEvents: false", "windowRules: false"),
    ),
    ExperimentalContract(
        scenario_compositor="scroll",
        backend_id="scroll",
        config_slug="scroll",
        session_exec="scroll",
        session_tryexec="scroll",
        desktop_name="scroll",
        shell_backend_file="I3Backend.qml",
        supports_workspace_switch=True,
        required_capabilities=("workspaces: connected", "workspaceFocus: connected", "dpms: connected"),
        forbidden_capabilities=("windowGeometry: false", "windowEvents: false", "windowRules: false"),
    ),
    ExperimentalContract(
        scenario_compositor="mangowc",
        backend_id="mango",
        config_slug="mango",
        session_exec="mango",
        session_tryexec="mango",
        desktop_name="mango",
        shell_backend_file="MangoBackend.qml",
        supports_workspace_switch=True,
        required_capabilities=("tags: connected", "windowGeometry: connected", "windowEvents: connected"),
        forbidden_capabilities=("workspaces: false", "workspaceFocus: false", "windowRules: false"),
    ),
    ExperimentalContract(
        scenario_compositor="miraclewm",
        backend_id="miracle",
        config_slug="miracle-wm",
        session_exec="miracle-wm",
        session_tryexec="miracle-wm",
        desktop_name="miracle-wm",
        shell_backend_file="I3Backend.qml",
        supports_workspace_switch=False,
        required_capabilities=("workspaces: connected", "workspaceFocus: connected", "dpms: connected"),
        forbidden_capabilities=("windowGeometry: false", "windowEvents: false", "windowRules: false"),
    ),
    ExperimentalContract(
        scenario_compositor="labwc",
        backend_id="labwc",
        config_slug="labwc",
        session_exec="labwc",
        session_tryexec="labwc",
        desktop_name="labwc",
        shell_backend_file="LabwcBackend.qml",
        supports_workspace_switch=False,
        required_capabilities=(),
        forbidden_capabilities=("workspaces: false", "tags: false", "extWorkspace: false"),
    ),
)

_ACTION_KEYS = {"key", "type", "pointer", "scroll", "hover"}
_QS_IPC_RE = re.compile(r"qs\s+ipc\s+call\s+([A-Za-z0-9_.]+)\s+([A-Za-z0-9_]+)")
_ALLOWED_QS_IPC: dict[str, set[str]] = {
    "wallpaper": {"list"},
    "debug": {"bars"},
    "drawers": {"state"},
    "lock": {"isLocked"},
}


class _CaseConfigParser(configparser.ConfigParser):
    def optionxform(self, optionstr: str) -> str:
        return optionstr


def _parse_ini(path: Path) -> configparser.ConfigParser:
    cp = _CaseConfigParser(strict=True, interpolation=None)
    cp.read_string(path.read_text(encoding="utf-8"))
    return cp


def _load_scenario(spec: ExperimentalContract) -> Scenario:
    path = REPO_ROOT / "scenarios" / "compositors" / f"{spec.scenario_compositor}-desktop-baseline.yaml"
    return load(path)


@pytest.mark.parametrize("spec", EXPERIMENTAL_CONTRACTS, ids=lambda s: s.scenario_compositor)
def test_experimental_scenario_steps_keys_media_and_ipc(spec: ExperimentalContract) -> None:
    sc = _load_scenario(spec)
    assert sc.requires["engine"] == "native"
    assert sc.requires["compositor"] == spec.scenario_compositor
    assert sc.requires["outputs"] == 1
    assert sc.requires["resolution"] == "1280x800"
    assert sc.setup["layout"] == "hornero-left"
    assert sc.setup["theme"] == "hornero-signal-day"
    assert spec.scenario_compositor in _COMPOSITOR_PROCESS_PROBES

    actions = 0
    screenshots: set[str] = set()
    keys_pressed: list[str] = []
    probes: list[dict[str, object]] = []

    for step in sc.steps:
        kind = next(k for k in step if k != "note")
        if kind in _ACTION_KEYS:
            actions += 1
        if kind == "key":
            chord = str(step["key"])
            assert parse_key(chord), f"{sc.id}: invalid key chord {chord!r}"
            keys_pressed.append(chord)
        elif kind == "screenshot":
            screenshots.add(str(step["screenshot"]))
        elif kind == "probe":
            probes.append(step["probe"])

    for check in sc.proof:
        if "probe" in check:
            probes.append(check["probe"])
        elif "screenshot" in check:
            screenshots.add(str(check["screenshot"]))

    assert actions <= sc.max_actions, f"{sc.id}: {actions} actions exceed budget {sc.max_actions}"
    for media_name in sc.media:
        assert media_name in screenshots, f"{sc.id}: media {media_name!r} has no matching screenshot step"

    # Expected baseline workflow keys and workspace/tag switch boundaries.
    for required_key in ("super+d", "super+shift+b", "super+,", "super+l"):
        assert required_key in keys_pressed, f"{sc.id}: missing expected key {required_key!r}"
    if spec.supports_workspace_switch:
        assert "super+2" in keys_pressed and "super+1" in keys_pressed
    else:
        assert "super+2" not in keys_pressed and "super+1" not in keys_pressed

    # Every qs ipc call in the scenario must target a known Shell IPC endpoint,
    # and every probe must parse cleanly with bash -n.
    seen_detect = False
    seen_portal = False
    for probe in probes:
        run_cmd = str(probe["run"])
        parsed = subprocess.run(["bash", "-n"], input=run_cmd, text=True, capture_output=True, check=False)
        assert parsed.returncode == 0, f"{sc.id}: bash -n failed: {parsed.stderr}"
        for target, fn in _QS_IPC_RE.findall(run_cmd):
            assert target in _ALLOWED_QS_IPC, f"{sc.id}: unexpected IPC target {target!r}"
            assert fn in _ALLOWED_QS_IPC[target], f"{sc.id}: unexpected IPC call {target}.{fn}"
        if "horneroctl --json compositor detect" in run_cmd and f'"{spec.backend_id}"' in run_cmd:
            seen_detect = True
        if "org.freedesktop.portal.ScreenCast" in run_cmd:
            seen_portal = True

    assert seen_detect, f"{sc.id}: proof must verify horneroctl compositor detect for {spec.backend_id!r}"
    assert seen_portal, f"{sc.id}: must verify ScreenCast portal interface"


def test_experimental_compositors_stay_non_passing_in_matrix_and_triage() -> None:
    matrix = generate_matrix(REPO_ROOT, REPO_ROOT / "docs/evidence/runs")
    triage = yaml.safe_load((REPO_ROOT / "docs/scenario-triage.yaml").read_text(encoding="utf-8"))
    for spec in EXPERIMENTAL_CONTRACTS:
        sid = f"compositors/{spec.scenario_compositor}-desktop-baseline"
        entry = triage["scenarios"][sid]
        assert entry["decision"] == "fix"
        assert "NOT RUN" in entry["rationale"]
        assert "No PASS is claimed" in entry["rationale"]
        row = next(
            (line for line in matrix.splitlines() if line.startswith(f"| `{sid}` |")),
            None,
        )
        assert row is not None, f"missing matrix row for {sid}"
        assert "| Never executed |" in row
        assert "| PASS |" not in row


def test_experimental_report_documents_support_boundary_and_not_run() -> None:
    report = (REPO_ROOT / "docs/COMPOSITOR-EXPERIMENTAL-REPORT.md").read_text(encoding="utf-8")
    assert "Hyprland" in report and "Supported (default)" in report
    assert "Niri" in report and "Supported (capability-bounded)" in report
    assert "`NOT RUN`" in report
    for spec in EXPERIMENTAL_CONTRACTS:
        sid = f"compositors/{spec.scenario_compositor}-desktop-baseline"
        assert sid in report
        assert spec.session_exec in report
    # Ensure no false live-pass claim exists anywhere in the report.
    assert "all 5 passed" not in report.lower()


@pytest.mark.parametrize("spec", EXPERIMENTAL_CONTRACTS, ids=lambda s: s.scenario_compositor)
def test_sibling_config_sessions_portals_and_keybinds_align(spec: ExperimentalContract) -> None:
    desktop_dir = CONFIG_REPO / "desktop"
    if not desktop_dir.is_dir():
        pytest.skip("sibling HorneroOS/config checkout not present")

    session_file = desktop_dir / "wayland-sessions" / f"hornero-{spec.config_slug}.desktop"
    assert session_file.is_file(), f"missing session file {session_file}"
    entry = _parse_ini(session_file)["Desktop Entry"]
    assert entry["Exec"] == spec.session_exec
    assert entry["TryExec"] == spec.session_tryexec
    assert entry["DesktopNames"].rstrip(";") == spec.desktop_name
    assert "Experimental" in entry["Name"]

    portal_file = desktop_dir / "xdg-desktop-portal" / f"{spec.config_slug}-portals.conf"
    assert portal_file.is_file(), f"missing portal file {portal_file}"
    portal_cp = _parse_ini(portal_file)
    assert portal_cp["preferred"]["org.freedesktop.impl.portal.ScreenCast"] == "wlr;"

    # Verify the baseline scenario's keybindings exist in the shipped config.
    cfg_dir = desktop_dir / spec.config_slug
    if spec.config_slug in ("sway", "scroll"):
        kb_text = (cfg_dir / "hornero-keybinds.conf").read_text(encoding="utf-8")
        assert "$mod+d exec horneroctl apps launch" in kb_text
        assert "$mod+Shift+b exec horneroctl shell ipc -- call drawers toggle layoutPicker" in kb_text
        assert "$mod+comma exec horneroctl shell ipc -- call controlCenter open appearance" in kb_text
        assert "$mod+l exec horneroctl shell ipc -- call lock lock" in kb_text
        assert "$mod+1 workspace number 1" in kb_text
        assert "$mod+2 workspace number 2" in kb_text
    elif spec.config_slug == "mango":
        kb_text = (cfg_dir / "hornero-keybinds.conf").read_text(encoding="utf-8")
        assert "bind=SUPER,D,spawn,horneroctl apps launch" in kb_text
        assert "bind=SUPER+SHIFT,B,spawn,horneroctl shell ipc -- call drawers toggle layoutPicker" in kb_text
        assert "bind=SUPER,Comma,spawn,horneroctl shell ipc -- call controlCenter open appearance" in kb_text
        assert "bind=SUPER,L,spawn,horneroctl shell ipc -- call lock lock" in kb_text
        assert "bind=SUPER,1,view,1" in kb_text
        assert "bind=SUPER,2,view,2" in kb_text
    elif spec.config_slug == "miracle-wm":
        miracle_cfg = yaml.safe_load((cfg_dir / "config.yaml").read_text(encoding="utf-8"))
        assert miracle_cfg["custom_actions"]
        by_key = {(tuple(a["modifiers"]), a["key"]): a["command"] for a in miracle_cfg["custom_actions"]}
        assert by_key[(("meta",), "KEY_D")] == "horneroctl apps launch"
        assert (
            by_key[(("meta", "shift"), "KEY_B")] == "horneroctl shell ipc -- call drawers toggle layoutPicker"
        )
        assert (
            by_key[(("meta",), "KEY_COMMA")] == "horneroctl shell ipc -- call controlCenter open appearance"
        )
        assert by_key[(("meta",), "KEY_L")] == "horneroctl shell ipc -- call lock lock"
        assert (("meta",), "KEY_1") not in by_key
        assert (("meta",), "KEY_2") not in by_key
    elif spec.config_slug == "labwc":
        ns = {"ob": "http://openbox.org/3.4/rc"}
        root = ET.parse(cfg_dir / "rc.xml").getroot()
        bindings = {
            kb.attrib["key"]: kb.findtext("ob:action/ob:command", default="", namespaces=ns)
            for kb in root.findall("./ob:keyboard/ob:keybind", namespaces=ns)
        }
        assert bindings["W-d"] == "horneroctl apps launch"
        assert bindings["W-S-b"] == "horneroctl shell ipc -- call drawers toggle layoutPicker"
        assert bindings["W-comma"] == "horneroctl shell ipc -- call controlCenter open appearance"
        assert bindings["W-l"] == "horneroctl shell ipc -- call lock lock"
        assert "W-1" not in bindings and "W-2" not in bindings


@pytest.mark.parametrize("spec", EXPERIMENTAL_CONTRACTS, ids=lambda s: s.scenario_compositor)
def test_sibling_shell_backend_capabilities_and_ipc_targets_align(spec: ExperimentalContract) -> None:
    comp_dir = SHELL_REPO / "services" / "compositor"
    if not comp_dir.is_dir():
        pytest.skip("sibling HorneroOS/shell checkout not present")

    facade = (SHELL_REPO / "services" / "Compositor.qml").read_text(encoding="utf-8")
    assert f'"{spec.backend_id}"' in facade
    backend_src = (comp_dir / spec.shell_backend_file).read_text(encoding="utf-8")
    for cap_line in spec.required_capabilities:
        assert cap_line in backend_src, f"{spec.shell_backend_file}: missing {cap_line!r}"
    for cap_line in spec.forbidden_capabilities:
        assert cap_line in backend_src, f"{spec.shell_backend_file}: expected {cap_line!r}"

    # Verify IPC handlers referenced by the scenario exist in Shell QML.
    ipc_doc = (SHELL_REPO / "docs" / "IPC.md").read_text(encoding="utf-8")
    for target in _ALLOWED_QS_IPC:
        assert f"`{target}`" in ipc_doc


def test_sibling_hornero_edition_catalogue_bounds_public_support() -> None:
    catalogue_path = HORNERO_REPO / "editions" / "catalogue.yaml"
    if not catalogue_path.is_file():
        pytest.skip("sibling HorneroOS/hornero checkout not present")

    catalogue = yaml.safe_load(catalogue_path.read_text(encoding="utf-8"))
    assert catalogue["editions"]["desktop"]["compositor"]["default"] == "hyprland"
    assert catalogue["editions"]["desktop"]["compositor"]["supported"] == ["hyprland", "niri"]
    assert catalogue["compositors"]["hyprland"]["maturity"] == "supported"
    assert catalogue["compositors"]["niri"]["maturity"] == "supported"
    assert catalogue["compositors"]["labwc"]["maturity"] == "planned"
    for absent in ("sway", "scroll", "mango", "mangowc", "miracle", "miracle-wm"):
        assert absent not in catalogue["editions"]["desktop"]["compositor"]["supported"]
