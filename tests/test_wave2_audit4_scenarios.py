"""Contract tests for Wave 2C Audit 4 acceptance scenarios."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import yaml

from hornero_qa.cli import main
from hornero_qa.scenario import load

REPO_ROOT = Path(__file__).resolve().parent.parent
SCENARIOS_DIR = REPO_ROOT / "scenarios"
TRIAGE_PATH = REPO_ROOT / "docs" / "scenario-triage.yaml"

WAVE2_AUDIT4_IDS = (
    "bars/tray-status-items",
    "apps/store-and-welcome-smoke",
    "perf/interaction-latency",
)


@pytest.mark.parametrize("scenario_id", WAVE2_AUDIT4_IDS)
def test_audit4_scenarios_validate_and_have_valid_shell_probes(scenario_id: str) -> None:
    sc = load(SCENARIOS_DIR / f"{scenario_id}.yaml")
    assert sc.id == scenario_id
    assert sc.requires.get("engine") == "native"
    assert sc.requires.get("compositor") == "hyprland"
    assert sc.proof

    cmds = list(sc.setup.get("commands") or []) + [
        str(item["probe"]["run"]) for item in sc.steps + sc.proof if "probe" in item
    ]
    assert cmds, f"{scenario_id} must include probe commands"
    for cmd in cmds:
        checked = subprocess.run(["bash", "-n"], input=cmd, text=True, capture_output=True, check=False)
        assert checked.returncode == 0, f"shell syntax error in {scenario_id}: {cmd!r}: {checked.stderr}"


def test_tray_status_items_covers_sizing_compact_empty_and_hover() -> None:
    sc = load(SCENARIOS_DIR / "bars" / "tray-status-items.yaml")
    assert "shell#755" in sc.covers
    all_text = sc.text
    assert "Density.iconPx" in all_text
    assert "Tray.qml" in all_text
    assert "TrayItem.qml" in all_text
    assert any("hover" in step for step in sc.steps)


def test_store_and_welcome_smoke_covers_apps_and_welcome_contracts() -> None:
    sc = load(SCENARIOS_DIR / "apps" / "store-and-welcome-smoke.yaml")
    assert "shell#752" in sc.covers
    assert "shell#753" in sc.covers
    keys = [step["key"] for step in sc.steps if "key" in step]
    for expected_key in ("ctrl+f", "ctrl+1", "ctrl+2", "ctrl+3", "escape"):
        assert expected_key in keys, f"missing expected key step {expected_key!r}"
    proof_cmds = " ".join(str(p["probe"]["run"]) for p in sc.proof if "probe" in p)
    assert "horneroctl --json store list" in proof_cmds
    assert "horneroctl --json store search firefox" in proof_cmds
    assert "AppsWindow.qml" in proof_cmds


def test_interaction_latency_covers_mem_available_rss_and_launcher_ipc() -> None:
    sc = load(SCENARIOS_DIR / "perf" / "interaction-latency.yaml")
    assert "qa#102" in sc.covers
    probes = [p["probe"] for p in sc.proof if "probe" in p]
    mem_probe = next(p for p in probes if "max_rss_kb" in p)
    assert mem_probe["max_rss_kb"] > 0
    assert "MemAvailable" in mem_probe["run"]
    assert "MemTotal" in mem_probe["run"]
    ipc_probe = next(p for p in probes if "max_ipc_ms" in p)
    assert ipc_probe["max_ipc_ms"] > 0
    assert "launcher_open_ms" in ipc_probe["run"]


def test_audit4_triage_does_not_claim_unearned_pass() -> None:
    triage = yaml.safe_load(TRIAGE_PATH.read_text(encoding="utf-8"))
    entries = triage["scenarios"]
    for sid in WAVE2_AUDIT4_IDS:
        assert sid in entries
        entry = entries[sid]
        assert entry["decision"] == "fix"
        assert "NOT RUN" in entry["rationale"]
        assert "no PASS is claimed" in entry["rationale"]


def test_cli_list_includes_audit4_scenarios(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["list"]) == 0
    out = capsys.readouterr().out
    for sid in WAVE2_AUDIT4_IDS:
        assert sid in out
