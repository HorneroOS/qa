"""Acceptance contract and scenario-validation tests for M4a visual hover, perf/SCX, and EAC gaming gates."""

from __future__ import annotations

import json
import re
from typing import Any

import pytest
import yaml

from hornero_qa.acceptance_contracts import (
    REQUIRED_PERF_PROFILES,
    REQUIRED_PERSONALITIES,
    REQUIRED_WORKSTATION_SLICES,
    detect_hover_oscillation,
    validate_boot_eac_plan_payload,
    validate_debug_dump_panels,
    validate_epic_fortnite_catalog,
    validate_gaming_doctor_payload,
    validate_kernel_remove_unsafe,
    validate_perf_list_payload,
    validate_repo_plan_payload,
    validate_repo_status_payload,
    validate_sbctl_db_no_eac,
    validate_security_status_payload,
)
from hornero_qa.scenario import REPO_ROOT, load

NEW_SCENARIOS = (
    "visual/dashboard-hover-stability",
    "visual/personalities-and-reduced-motion",
    "perf/kernel-and-repo-contracts",
    "perf/scx-and-workstation-slices",
    "gaming/eac-secureboot-readiness",
    "gaming/epic-fortnite-catalog-consent",
)

FORBIDDEN_MUTATING_PROOF_RE = re.compile(
    r"(?:^|[;&|\n]\s*)(?:sudo\s+)?(?:tpm2_clear|sbctl\s+sign|efibootmgr\s+--create|pacman\s+-(?:S(?:yu)?|Rns))\b"
    r"|subprocess\.(?:run|check_output|Popen)\([^)]*['\"](?:tpm2_clear|sbctl|efibootmgr|pacman)['\"]"
)


@pytest.mark.parametrize("scenario_id", NEW_SCENARIOS)
def test_new_scenario_loads_and_has_read_only_proof(scenario_id: str) -> None:
    path = REPO_ROOT / "scenarios" / f"{scenario_id}.yaml"
    assert path.is_file(), f"missing scenario {path}"
    sc = load(path)
    assert sc.id == scenario_id
    assert len(sc.proof) >= 2
    for check in sc.proof:
        if "probe" in check:
            run_cmd = str(check["probe"]["run"])
            assert not FORBIDDEN_MUTATING_PROOF_RE.search(run_cmd), (
                f"{scenario_id} proof probe contains mutating command: {run_cmd}"
            )


def test_visual_hover_and_personality_scenarios_cover_requirements() -> None:
    hover_sc = load(REPO_ROOT / "scenarios" / "visual" / "dashboard-hover-stability.yaml")
    assert hover_sc.requires["compositor"] == "hyprland"
    assert any("pointer" in s for s in hover_sc.steps)
    assert any("hover" in s for s in hover_sc.steps)
    proof_runs = "\n".join(str(p["probe"]["run"]) for p in hover_sc.proof if "probe" in p)
    assert "debug" in proof_runs and "dump" in proof_runs
    assert "configerrors" in proof_runs
    assert "QQmlContext" in proof_runs

    pers_sc = load(REPO_ROOT / "scenarios" / "visual" / "personalities-and-reduced-motion.yaml")
    assert pers_sc.motion_profile == "reduced"
    blob = pers_sc.text.lower()
    for p in REQUIRED_PERSONALITIES:
        assert p in blob, f"missing personality {p} in personalities scenario"
    for t in ("hornero-signal-day", "hornero-signal-alabaster", "hornero-signal-night"):
        assert t in blob, f"missing theme {t} in personalities scenario"


def test_detect_hover_oscillation() -> None:
    assert detect_hover_oscillation([]) == []
    assert detect_hover_oscillation([False, True, True, True, False]) == []
    assert detect_hover_oscillation([True, False, True]) == [2]
    assert detect_hover_oscillation([True, True, False, True, False, True]) == [3, 5]


def test_validate_debug_dump_panels_rejects_negative_toast_height() -> None:
    bad_dump = {"panels": [{"name": "Toasts", "width": 414, "height": -4}]}
    errors = validate_debug_dump_panels(bad_dump)
    assert errors == ["panel Toasts has negative height -4"]

    good_dump = {"panels": [{"name": "Toasts", "width": 414, "height": 0}]}
    assert validate_debug_dump_panels(good_dump) == []


def test_kernel_and_repo_contract_validators() -> None:
    assert (
        validate_kernel_remove_unsafe(
            {"ok": False, "data": {"error_code": "kernel.remove_unsafe", "reason": "running_kernel"}}
        )
        == []
    )
    assert validate_kernel_remove_unsafe({"ok": True, "data": {}})

    assert (
        validate_repo_status_payload(
            {
                "ok": True,
                "data": {
                    "sig_level_valid": "true",
                    "sig_level_detail": "Required DatabaseOptional",
                    "signing_key_id": "F3B607488DB35A47",
                },
            }
        )
        == []
    )
    assert validate_repo_status_payload(
        {
            "ok": True,
            "data": {
                "sig_level_valid": "false",
                "sig_level_detail": "TrustAll",
                "signing_key_id": "F3B607488DB35A47",
            },
        }
    )

    assert (
        validate_repo_plan_payload(
            {
                "ok": True,
                "data": {
                    "target": "level1",
                    "sig_level": "Required DatabaseOptional",
                    "steps": "pacman -Syu",
                    "replaces_userspace": "false",
                },
            },
            level="level1",
        )
        == []
    )
    assert validate_repo_plan_payload(
        {
            "ok": True,
            "data": {
                "target": "level1",
                "sig_level": "Required DatabaseOptional",
                "steps": "pacman -Sy linux-cachyos",
                "replaces_userspace": "true",
            },
        },
        level="level1",
    )


def test_perf_list_validator() -> None:
    profiles = [{"id": pid} for pid in REQUIRED_PERF_PROFILES]
    assert validate_perf_list_payload({"ok": True, "data": {"profiles": json.dumps(profiles)}}) == []
    assert validate_perf_list_payload({"ok": True, "data": {"profiles": json.dumps(profiles[:-1])}})


def test_sbctl_security_boot_and_gaming_doctor_validators() -> None:
    assert validate_sbctl_db_no_eac(["/boot/vmlinuz-linux", "/boot/EFI/BOOT/BOOTX64.EFI"]) == []
    violations = validate_sbctl_db_no_eac(
        ["/boot/vmlinuz-linux-cachyos-eac", "/boot/EFI/hornero-eac/systemd-bootx64.efi"]
    )
    assert len(violations) == 2

    assert (
        validate_security_status_payload(
            {"ok": True, "data": {"status": "firmware-action", "sbctl_violation": "false"}}
        )
        == []
    )
    assert validate_security_status_payload(
        {"ok": True, "data": {"status": "ready", "sbctl_violation": "true"}}
    )

    assert (
        validate_boot_eac_plan_payload(
            {
                "ok": True,
                "data": {
                    "isolated_efi": "/boot/EFI/hornero-eac/systemd-bootx64.efi",
                    "chainload_grub": "false",
                    "preserves_bootx64": "true",
                },
            }
        )
        == []
    )
    assert (
        validate_boot_eac_plan_payload({"ok": False, "data": {"error_code": "boot.bios_unsupported"}}) == []
    )
    assert validate_boot_eac_plan_payload(
        {
            "ok": True,
            "data": {
                "isolated_efi": "/boot/EFI/BOOT/BOOTX64.EFI",
                "chainload_grub": "true",
                "preserves_bootx64": "false",
            },
        }
    )

    valid_doctor: dict[str, Any] = {
        "ok": True,
        "message": "gaming doctor: local readiness is not upstream Epic acceptance",
        "data": {
            "scx-scheduler": "warn",
            "secure-boot": "warn",
            "tpm2": "ok",
            "luks-pcr7-recovery": "ok",
            "eac-kernel-signature": "warn",
            "upstream-eac-acceptance": "warn",
        },
    }
    assert validate_gaming_doctor_payload(valid_doctor) == []

    dishonest_doctor: dict[str, Any] = {
        "ok": True,
        "message": "gaming doctor: qualified for competitive play",
        "data": {**valid_doctor["data"], "upstream-eac-acceptance": "ok", "compatible": "ok"},
    }
    assert len(validate_gaming_doctor_payload(dishonest_doctor)) >= 3


def test_epic_fortnite_catalog_validator_rejects_missing_consent_and_deep_links() -> None:
    bad_catalog = {
        "apps": [
            {
                "id": "epic-games-launcher",
                "is_open_source": True,
                "requires_account": False,
                "recommended_source": "aur",
                "homepage": "http://example.invalid",
                "support_url": "https://www.epicgames.com/help/",
                "proprietary_consent": {"required": False},
            },
            {
                "id": "fortnite",
                "is_open_source": False,
                "requires_account": True,
                "recommended_source": "guided",
                "homepage": "https://www.fortnite.com/",
                "support_url": "epic://launch/fortnite",
                "proprietary_consent": {"required": True, "terms_url": "https://www.epicgames.com/tos"},
                "launcher_managed": False,
                "requires_launcher": "steam",
            },
        ]
    }
    errors = validate_epic_fortnite_catalog(bad_catalog)
    assert len(errors) >= 6


def test_sibling_hornero_config_shell_contracts_when_present() -> None:
    hornero_dir = REPO_ROOT.parent / "hornero"
    config_dir = REPO_ROOT.parent / "config"
    shell_dir = REPO_ROOT.parent / "shell"
    if not (hornero_dir.is_dir() and config_dir.is_dir() and shell_dir.is_dir()):
        pytest.skip("sibling HorneroOS checkouts not present")

    apps_doc = json.loads((hornero_dir / "catalog" / "apps.v1.json").read_text(encoding="utf-8"))
    assert validate_epic_fortnite_catalog(apps_doc) == []

    catalogue = yaml.safe_load((hornero_dir / "editions" / "catalogue.yaml").read_text(encoding="utf-8"))
    kernels = catalogue["kernels"]
    for req in ("linux", "linux-lts", "linux-zen", "linux-hardened", "linux-cachyos", "linux-cachyos-eac"):
        assert req in kernels
    defaults = [k for k, v in kernels.items() if v.get("default") is True]
    assert defaults == ["linux"]

    for slice_name in REQUIRED_WORKSTATION_SLICES:
        assert (config_dir / "desktop" / "systemd" / "user" / slice_name).is_file()
    acct_conf = (
        config_dir / "system" / "systemd-slice" / "user-.slice.d" / "10-hornero-workstation.conf"
    ).read_text(encoding="utf-8")
    for prop in ("CPUAccounting=true", "IOAccounting=true", "MemoryAccounting=true"):
        assert prop in acct_conf

    interactions_qml = (shell_dir / "modules" / "drawers" / "Interactions.qml").read_text(encoding="utf-8")
    assert "HoverHandler {" in interactions_qml and "pointerTracker" in interactions_qml
    toasts_qml = (shell_dir / "modules" / "utilities" / "toasts" / "Toasts.qml").read_text(encoding="utf-8")
    assert "Math.max(0, h)" in toasts_qml
