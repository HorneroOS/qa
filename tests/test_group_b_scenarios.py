"""Contract tests for Group B scenarios (#98, #101, #102)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import yaml

from hornero_qa.cli import main
from hornero_qa.scenario import load

REPO_ROOT = Path(__file__).resolve().parents[1]
SCENARIOS_DIR = REPO_ROOT / "scenarios"
TRIAGE_PATH = REPO_ROOT / "docs" / "scenario-triage.yaml"


@pytest.mark.parametrize(
    "scenario_id",
    [
        "install/clean-arch-adoption",
        "install/dirty-hyprland-migration",
        "a11y/atspi-shell-navigation",
    ],
)
def test_group_b_scenarios_validate_and_have_valid_shell_probes(scenario_id: str) -> None:
    sc = load(SCENARIOS_DIR / f"{scenario_id}.yaml")
    assert sc.id == scenario_id
    assert sc.proof
    cmds = list(sc.setup.get("commands") or []) + [
        str(item["probe"]["run"]) for item in sc.steps + sc.proof if "probe" in item
    ]
    assert cmds
    for cmd in cmds:
        checked = subprocess.run(["bash", "-n"], input=cmd, text=True, capture_output=True, check=False)
        assert checked.returncode == 0, f"shell syntax error in {scenario_id}: {cmd!r}: {checked.stderr}"

    triage = yaml.safe_load(TRIAGE_PATH.read_text(encoding="utf-8"))["scenarios"]
    assert scenario_id in triage
    assert triage[scenario_id]["decision"] == "fix"
    assert "no PASS is claimed" in triage[scenario_id]["rationale"]


def test_dirty_hyprland_migration_contracts() -> None:
    sc = load(SCENARIOS_DIR / "install" / "dirty-hyprland-migration.yaml")
    assert "qa#98" in sc.covers
    blob = sc.text
    assert "seed-user.sh" in blob
    assert "user-bind-marker" in blob
    assert "configerrors" in blob
    assert "uninstall" in blob


def test_atspi_accessibility_contracts() -> None:
    sc = load(SCENARIOS_DIR / "a11y" / "atspi-shell-navigation.yaml")
    assert "qa#102" in sc.covers
    blob = sc.text
    assert "Atspi" in blob
    assert "org.a11y.Bus" in blob
    assert "Accessible.name" in blob
    assert any(step.get("key") == "tab" for step in sc.steps)


@pytest.mark.parametrize(
    "name",
    [
        "popout-placement-top",
        "popout-placement-bottom",
        "popout-placement-left",
        "popout-placement-right",
        "popout-placement-cockpit-dual",
        "popout-close-empty-surface",
    ],
)
def test_popout_scenarios_use_dynamic_hover_instead_of_bar_coordinates(name: str) -> None:
    sc = load(SCENARIOS_DIR / "bars" / f"{name}.yaml")
    hovers = [step["hover"] for step in sc.steps if "hover" in step]
    assert any("popout" in h and "edge" in h for h in hovers)
    assert any(h.get("away") is True for h in hovers)
    if name.startswith("popout-placement-"):
        assert not any("pointer" in step for step in sc.steps)


def test_cli_list_includes_group_b_scenarios(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["list"]) == 0
    out = capsys.readouterr().out
    assert "install/dirty-hyprland-migration" in out
    assert "a11y/atspi-shell-navigation" in out
