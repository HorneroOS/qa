"""Deterministic regression tests for Witty native terminal integration contracts."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

from hornero_qa.scenario import load

REPO_ROOT = Path(__file__).resolve().parent.parent
SCENARIO_PATH = REPO_ROOT / "scenarios" / "apps" / "witty-terminal-integration.yaml"

SAMPLE_WITTY_CONFIG = """\
theme = Hornero Dynamic
font-family = IBM Plex Mono
font-size = 12.0
cursor-style = block
cursor-style-blink = false
background-opacity = 1.0
window-decoration = false
window-padding-x = 15
window-padding-y = 15
"""

SAMPLE_SIGNAL_NIGHT_THEME = """\
# Hornero Signal palette for hornero-signal-night
palette = 0=#24303D
palette = 1=#FF8494
palette = 2=#8DDBAF
palette = 3=#F2AC52
palette = 4=#8BCEF0
palette = 5=#C9A5F5
palette = 6=#76D8CE
palette = 7=#C5D0DC
palette = 8=#8393A6
palette = 9=#FFA6B2
palette = 10=#B2EBC9
palette = 11=#FFC87D
palette = 12=#B2E0F8
palette = 13=#DEC4FA
palette = 14=#A3EAE2
palette = 15=#E6EBF1
background = #141B24
foreground = #E6EBF1
cursor-color = #F2AC52
cursor-text = #1E1304
selection-background = #163345
selection-foreground = #D6EFFC
"""

SAMPLE_DESKTOP_ENTRY = """\
[Desktop Entry]
Version=1.0
Name=Witty
Type=Application
TryExec=/usr/bin/witty
Exec=/usr/bin/witty
Icon=com.witty_terminal.witty
Categories=System;TerminalEmulator;
StartupWMClass=com.witty_terminal.witty
Terminal=false
X-TerminalArgExec=-e
X-TerminalArgAppId=--class=
"""


def _all_scenario_commands() -> list[str]:
    sc = load(SCENARIO_PATH)
    cmds: list[str] = list(sc.setup.get("commands") or [])
    for step in sc.steps:
        if isinstance(step, dict) and "probe" in step:
            cmds.append(str(step["probe"]["run"]))
    for item in sc.proof:
        if isinstance(item, dict) and "probe" in item:
            cmds.append(str(item["probe"]["run"]))
    return cmds


def test_witty_scenario_schema_syntax_and_contract_coverage() -> None:
    """Scenario parses cleanly, passes bash -n, and covers all 5 integration contracts."""
    sc = load(SCENARIO_PATH)
    assert sc.id == "apps/witty-terminal-integration"
    assert sc.requires.get("compositor") == "hyprland"
    assert sc.setup.get("theme") == "hornero-signal-night"

    cmds = _all_scenario_commands()
    assert cmds, "Scenario must define setup and proof commands"
    joined = "\n".join(cmds)

    # 1. Config validation
    assert "witty +validate-config" in joined
    # 2. Theme live-reload contract (Signal Night -> Signal Day -> Signal Night + sync)
    assert "Hornero Dynamic" in joined
    assert "horneroctl appearance sync --yes" in joined
    # 3. Desktop entry and reverse-DNS window class matching
    assert "com.witty_terminal.witty.desktop" in joined
    assert "StartupWMClass=com.witty_terminal.witty" in joined
    assert "com.witty_terminal.witty" in joined
    # 4. Default terminal resolution (Exo + XDG + Shell)
    assert "config default-apps list" in joined
    assert "terminal_xdg" in joined
    assert "terminal_shell_id" in joined
    # 5. Fallback preservation
    assert "terminals_available" in joined

    for cmd in cmds:
        res = subprocess.run(
            ["bash", "-n"],
            input=cmd,
            text=True,
            capture_output=True,
            check=False,
        )
        assert res.returncode == 0, f"bash syntax error in probe {cmd!r}: {res.stderr}"


def test_witty_theme_desktop_entry_and_isolated_config_validation(tmp_path: Path) -> None:
    """Hermetic fixture verifies Witty theme syntax, desktop class contract, and native parser."""
    # Desktop entry contract
    desktop_file = tmp_path / "com.witty_terminal.witty.desktop"
    desktop_file.write_text(SAMPLE_DESKTOP_ENTRY, encoding="utf-8")
    desktop_text = desktop_file.read_text(encoding="utf-8")
    assert "StartupWMClass=com.witty_terminal.witty" in desktop_text
    assert "Icon=com.witty_terminal.witty" in desktop_text
    assert "Categories=System;TerminalEmulator;" in desktop_text

    # Theme palette grammar contract (16 ANSI entries + 6 semantic keys)
    palette_indices = sorted(
        int(m.group(1))
        for m in re.finditer(r"^palette = (\d+)=#[0-9A-Fa-f]{6}$", SAMPLE_SIGNAL_NIGHT_THEME, re.M)
    )
    assert palette_indices == list(range(16))
    for key in (
        "background",
        "foreground",
        "cursor-color",
        "cursor-text",
        "selection-background",
        "selection-foreground",
    ):
        assert re.search(rf"(?m)^{key} = #[0-9A-Fa-f]{{6}}$", SAMPLE_SIGNAL_NIGHT_THEME)

    # Isolated XDG config tree (never reads or writes operator HOME)
    xdg_config = tmp_path / "xdg-config"
    witty_themes = xdg_config / "witty" / "themes"
    witty_themes.mkdir(parents=True)
    cfg_path = xdg_config / "witty" / "config.witty"
    theme_path = witty_themes / "Hornero Dynamic"
    cfg_path.write_text(SAMPLE_WITTY_CONFIG, encoding="utf-8")
    theme_path.write_text(SAMPLE_SIGNAL_NIGHT_THEME, encoding="utf-8")

    # When witty is installed on the test host, run native parser validation hermetically.
    witty_bin = shutil.which("witty")
    if witty_bin:
        env = dict(os.environ)
        env["HOME"] = str(tmp_path / "fake-home")
        env["XDG_CONFIG_HOME"] = str(xdg_config)
        valid = subprocess.run(
            [witty_bin, "+validate-config"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert valid.returncode == 0, valid.stdout + valid.stderr

        # Corrupt config must be rejected by witty +validate-config.
        bad_cfg = tmp_path / "bad.witty"
        bad_cfg.write_text("nonexistent-hornero-option = 1\n", encoding="utf-8")
        invalid = subprocess.run(
            [witty_bin, "+validate-config", f"--config-file={bad_cfg}"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert invalid.returncode != 0
