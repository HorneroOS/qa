"""Typed acceptance-contract validators for visual hover, perf/SCX, kernel/repo, and EAC gaming."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

REQUIRED_PERSONALITIES = ("cozy", "signal", "kawaii", "quiet", "neo", "arcade")
REQUIRED_THEMES = (
    "hornero-signal-night",
    "hornero-signal-day",
    "hornero-signal-alabaster",
    "hornero-signal-contrast",
)
REQUIRED_PERF_PROFILES = (
    "balanced",
    "performance",
    "development",
    "studio",
    "gaming",
    "competitive-gaming",
    "battery",
)
REQUIRED_SCX_SCHEDULERS = (
    "scx_bpfland",
    "scx_lavd",
    "scx_rusty",
    "scx_flash",
    "scx_cosmos",
)
CONFLICTING_SCHEDULER_UNITS = (
    "auto-cpufreq.service",
    "tuned.service",
    "ananicy-cpp.service",
)
REQUIRED_WORKSTATION_SLICES = (
    "app-agents.slice",
    "app-models.slice",
    "app-games.slice",
    "app-studio.slice",
)
SECURITY_STATUS_STATES = frozenset(
    {"ready", "unsupported", "firmware-action", "reboot-required", "unverified"}
)
FORBIDDEN_EAC_SBCTL_MARKERS = (
    "cachyos-eac",
    "systemd-boot-cachyos-signed",
    "hornero-eac",
)
COMPETITIVE_GAMING_DOCTOR_KEYS = frozenset(
    {
        "scx-scheduler",
        "secure-boot",
        "tpm2",
        "luks-pcr7-recovery",
        "eac-kernel-signature",
        "upstream-eac-acceptance",
    }
)
FORBIDDEN_GAMING_CLAIM_KEYS = frozenset(
    {
        "compatible",
        "compatibility",
        "fps",
        "performance",
        "qualified",
        "supported_games",
    }
)


def detect_hover_oscillation(states: Sequence[bool]) -> list[int]:
    """Return sample indices where a hover-open surface oscillates (True -> False -> True)."""
    oscillations: list[int] = []
    for idx in range(2, len(states)):
        if states[idx - 2] and not states[idx - 1] and states[idx]:
            oscillations.append(idx)
    return oscillations


def validate_debug_dump_panels(dump: dict[str, Any]) -> list[str]:
    """Validate `qs ipc call debug dump` panel geometry (no negative dimensions)."""
    errors: list[str] = []
    panels = dump.get("panels")
    if not isinstance(panels, list):
        return ["missing panels list in debug dump"]
    for panel in panels:
        if not isinstance(panel, dict):
            errors.append("panel entry is not an object")
            continue
        name = str(panel.get("name", "<unnamed>"))
        width = panel.get("width", 0)
        height = panel.get("height", 0)
        if isinstance(width, (int, float)) and width < 0:
            errors.append(f"panel {name} has negative width {width}")
        if isinstance(height, (int, float)) and height < 0:
            errors.append(f"panel {name} has negative height {height}")
    return errors


def validate_kernel_remove_unsafe(payload: dict[str, Any]) -> list[str]:
    """Verify `horneroctl --json kernel plan remove <running>` fails closed with `kernel.remove_unsafe`."""
    errors: list[str] = []
    if payload.get("ok") is not False:
        errors.append("expected ok=false for unsafe kernel removal")
    data = payload.get("data")
    if not isinstance(data, dict) or data.get("error_code") != "kernel.remove_unsafe":
        errors.append("expected data.error_code == 'kernel.remove_unsafe'")
    return errors


def validate_repo_status_payload(payload: dict[str, Any]) -> list[str]:
    """Verify `horneroctl --json repo status` enforces SigLevel integrity and key pinning."""
    errors: list[str] = []
    if payload.get("ok") is not True:
        errors.append("repo status failed")
    data = payload.get("data")
    if not isinstance(data, dict):
        return [*errors, "missing data object"]
    if str(data.get("sig_level_valid", "")).lower() != "true":
        errors.append("sig_level_valid must be true")
    detail = str(data.get("sig_level_detail", "")).lower()
    if "trustall" in detail or "never" in detail:
        errors.append(f"unsafe SigLevel detail: {detail!r}")
    if data.get("signing_key_id") != "F3B607488DB35A47":
        errors.append("unexpected CachyOS signing_key_id")
    return errors


def validate_repo_plan_payload(payload: dict[str, Any], *, level: str) -> list[str]:
    """Verify `horneroctl --json repo plan <level>` uses full -Syu and preserves Arch userspace below L3."""
    errors: list[str] = []
    if payload.get("ok") is not True:
        return [f"repo plan {level} failed"]
    data = payload.get("data")
    if not isinstance(data, dict):
        return ["missing data object"]
    if data.get("target") != level:
        errors.append(f"expected target={level!r}, got {data.get('target')!r}")
    sig = str(data.get("sig_level", "")).lower()
    if "required" not in sig or "trustall" in sig or "never" in sig:
        errors.append(f"unsafe planned SigLevel: {sig!r}")
    if "pacman -syu" not in str(data.get("steps", "")).lower():
        errors.append("repo plan must require full `pacman -Syu` sync")
    replaces = str(data.get("replaces_userspace", "")).lower()
    if level in {"level1", "level2"} and replaces != "false":
        errors.append(f"{level} must not replace Arch userspace")
    if level == "level3" and replaces != "true":
        errors.append("level3 must explicitly mark replaces_userspace=true")
    return errors


def validate_perf_list_payload(payload: dict[str, Any]) -> list[str]:
    """Verify `horneroctl --json perf list` exposes all 7 canonical profiles."""
    if payload.get("ok") is not True:
        return ["perf list failed"]
    data = payload.get("data")
    if not isinstance(data, dict):
        return ["missing data object"]
    import json

    raw_profiles = data.get("profiles")
    if not isinstance(raw_profiles, str):
        return ["data.profiles must be an encoded JSON string"]
    try:
        profiles = json.loads(raw_profiles)
    except json.JSONDecodeError as exc:
        return [f"invalid data.profiles JSON: {exc}"]
    if not isinstance(profiles, list):
        return ["data.profiles must decode to a list"]
    ids = {str(item.get("id")) for item in profiles if isinstance(item, dict)}
    missing = [pid for pid in REQUIRED_PERF_PROFILES if pid not in ids]
    return [f"missing perf profiles: {', '.join(missing)}"] if missing else []


def validate_sbctl_db_no_eac(entries: Sequence[str]) -> list[str]:
    """Fail closed if any upstream EAC artifact is registered in sbctl auto-sign DB."""
    violations: list[str] = []
    for entry in entries:
        low = entry.lower()
        if any(marker in low for marker in FORBIDDEN_EAC_SBCTL_MARKERS):
            violations.append(entry)
    return violations


def validate_security_status_payload(payload: dict[str, Any]) -> list[str]:
    """Verify `horneroctl --json security status` classifies state honestly and fails closed on sbctl."""
    if payload.get("ok") is not True:
        return ["security status failed"]
    data = payload.get("data")
    if not isinstance(data, dict):
        return ["missing data object"]
    errors: list[str] = []
    status = str(data.get("status", ""))
    if status not in SECURITY_STATUS_STATES:
        errors.append(f"invalid security status {status!r}")
    if str(data.get("sbctl_violation", "")).lower() == "true":
        errors.append("strict no-resign policy violated: EAC artifact in sbctl auto-sign DB")
    return errors


def validate_boot_eac_plan_payload(payload: dict[str, Any]) -> list[str]:
    """Verify `horneroctl --json boot eac-plan --dry-run` keeps EAC isolated and non-destructive."""
    data = payload.get("data")
    if payload.get("ok") is False:
        if isinstance(data, dict) and data.get("error_code") == "boot.bios_unsupported":
            return []
        return ["boot eac-plan failed without boot.bios_unsupported"]
    if not isinstance(data, dict):
        return ["missing data object"]
    errors: list[str] = []
    if data.get("isolated_efi") != "/boot/EFI/hornero-eac/systemd-bootx64.efi":
        errors.append("unexpected isolated_efi path")
    if data.get("chainload_grub") != "false":
        errors.append("EAC boot entry must never chainload from GRUB")
    if data.get("preserves_bootx64") != "true":
        errors.append("EAC boot plan must preserve BOOTX64.EFI and existing boot entries")
    return errors


def validate_gaming_doctor_payload(payload: dict[str, Any]) -> list[str]:
    """Verify `horneroctl --json gaming doctor` distinguishes local readiness from upstream acceptance."""
    data = payload.get("data")
    if not isinstance(data, dict):
        return ["missing data object"]
    errors: list[str] = []
    keys = set(data.keys())
    missing = sorted(COMPETITIVE_GAMING_DOCTOR_KEYS - keys)
    if missing:
        errors.append(f"missing gaming doctor competitive keys: {', '.join(missing)}")
    bad_claims = sorted({k.lower() for k in keys} & FORBIDDEN_GAMING_CLAIM_KEYS)
    if bad_claims:
        errors.append(f"forbidden claim keys present: {', '.join(bad_claims)}")
    for k, val in data.items():
        if str(val) not in {"ok", "warn", "fail"}:
            errors.append(f"check {k} has invalid value {val!r}")
    if data.get("upstream-eac-acceptance") not in {"warn", "fail"}:
        errors.append("upstream-eac-acceptance must never claim unconditional 'ok'")
    msg = str(payload.get("message", ""))
    if "qualified" in msg.lower():
        errors.append("gaming doctor message must not claim hardware qualification")
    return errors


def validate_epic_fortnite_catalog(apps_doc: dict[str, Any]) -> list[str]:
    """Verify Epic Launcher & Fortnite catalog entries require consent without auth bypass."""
    apps = apps_doc.get("apps")
    if not isinstance(apps, list):
        return ["apps.v1.json missing 'apps' list"]
    by_id = {
        str(entry["id"]): entry
        for entry in apps
        if isinstance(entry, dict) and isinstance(entry.get("id"), str)
    }
    errors: list[str] = []
    for app_id in ("epic-games-launcher", "fortnite"):
        entry = by_id.get(app_id)
        if entry is None:
            errors.append(f"missing catalog entry {app_id!r}")
            continue
        if entry.get("is_open_source") is not False:
            errors.append(f"{app_id} must set is_open_source=false")
        if entry.get("requires_account") is not True:
            errors.append(f"{app_id} must set requires_account=true")
        if entry.get("recommended_source") != "guided":
            errors.append(f"{app_id} must use recommended_source='guided'")
        consent = entry.get("proprietary_consent")
        if not isinstance(consent, dict) or consent.get("required") is not True:
            errors.append(f"{app_id} must require proprietary_consent")
        elif not str(consent.get("terms_url", "")).startswith("https://"):
            errors.append(f"{app_id} proprietary_consent.terms_url must be https://")
        for url_field in ("homepage", "support_url"):
            if not str(entry.get(url_field, "")).startswith("https://"):
                errors.append(f"{app_id}.{url_field} must be an https:// URL")
        serialized = str(entry).lower()
        if "epic://" in serialized or "com.epicgames.launcher://" in serialized:
            errors.append(f"{app_id} must not invent custom deep links")
    fortnite = by_id.get("fortnite")
    if isinstance(fortnite, dict):
        if fortnite.get("launcher_managed") is not True:
            errors.append("fortnite must set launcher_managed=true")
        if fortnite.get("requires_launcher") != "epic-games-launcher":
            errors.append("fortnite must set requires_launcher='epic-games-launcher'")
        ac = fortnite.get("anti_cheat")
        if not isinstance(ac, dict):
            errors.append("fortnite must declare anti_cheat metadata")
        else:
            if ac.get("provider") != "Easy Anti-Cheat":
                errors.append("fortnite anti_cheat.provider must be 'Easy Anti-Cheat'")
            if ac.get("linux_support") != "proton-eac-v2":
                errors.append("fortnite anti_cheat.linux_support must be 'proton-eac-v2'")
            if ac.get("requires_secure_boot") is not True or ac.get("requires_signed_kernel") is not True:
                errors.append("fortnite anti_cheat must require Secure Boot and signed kernel")
    return errors
