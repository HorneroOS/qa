"""Fast contracts for the upgrade-reload regression scenario (2026-12-01).

The guest execution is NOT RUN: these tests pin the scenario's shape so the
contract cannot silently weaken (no in-place overwrite, no process-only
proof, no offscreen PASS claim).
"""

from __future__ import annotations

from hornero_qa.scenario import REPO_ROOT, load

SID = "upgrades/shell-reload-after-upgrade"
DOC = REPO_ROOT / "docs" / "UPGRADE-RELOAD.md"


def _scenario_text() -> str:
    return (REPO_ROOT / "scenarios" / "upgrades" / "shell-reload-after-upgrade.yaml").read_text(
        encoding="utf-8"
    )


def test_scenario_loads_and_is_guest_lane() -> None:
    sc = load(REPO_ROOT / "scenarios" / "upgrades" / "shell-reload-after-upgrade.yaml")
    assert sc.id == SID
    assert sc.requires.get("engine") == "native"
    assert sc.requires.get("compositor") == "hyprland"


def test_replacement_is_atomic_rename_not_inplace_overwrite() -> None:
    text = _scenario_text()
    commands = "\n".join(
        load(REPO_ROOT / "scenarios" / "upgrades" / "shell-reload-after-upgrade.yaml").setup["commands"]
    )
    assert 'mv "$root/shell.qml.new" "$src/shell.qml"' in commands
    assert "inode-after" in commands and "inode-before" in commands
    assert '> "$src/shell.qml"' not in commands
    assert 'cp "$src/shell.qml" "$root/shell.qml.orig"' in commands
    assert 'cp -a "$src" "$root/tree"' in commands
    assert "atomic-replace marker (semantically inert)" in text


def test_proof_requires_surfaces_not_just_a_live_process() -> None:
    sc = load(REPO_ROOT / "scenarios" / "upgrades" / "shell-reload-after-upgrade.yaml")
    runs = [check["probe"]["run"] for check in sc.proof if "probe" in check]
    assert any("pgrep -x qs" in run for run in runs)
    assert any("debug bars" in run for run in runs)
    assert any("hyprctl layers" in run for run in runs)


def test_docs_state_not_run_and_offscreen_limits() -> None:
    assert DOC.is_file()
    doc = DOC.read_text(encoding="utf-8")
    assert "NOT RUN" in doc
    assert "offscreen" in doc.lower()
    assert "no PASS is claimed" in doc
    assert "hornero-qa run upgrades/shell-reload-after-upgrade" in doc
    triage = (REPO_ROOT / "docs" / "scenario-triage.yaml").read_text(encoding="utf-8")
    assert f"{SID}:" in triage
