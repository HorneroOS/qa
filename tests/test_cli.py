from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from hornero_qa import cli, runner
from hornero_qa.cli import main
from hornero_qa.scenario import SCENARIO_DIR
from hornero_qa.state import QAState


def test_help_runs() -> None:
    assert main([]) == 0


def test_list_and_validate(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["list"]) == 0
    assert "smoke/desktop-ready" in capsys.readouterr().out
    assert main(["validate"]) == 0


def test_unknown_scenario_is_usage_error(tmp_path_factory: pytest.TempPathFactory) -> None:
    img = tmp_path_factory.mktemp("img") / "x.qcow2"
    img.write_bytes(b"")
    assert main(["run", "no/such-scenario", "--image", str(img)]) == 64


def test_matrix_check_resolves_output_from_repository_when_called_elsewhere(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path_factory.mktemp("outside-repo"))
    assert main(["matrix", "--check"]) == 0


@pytest.mark.parametrize("guard_status", [0, 1])
def test_check_without_vm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], guard_status: int
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "discover", lambda: [SCENARIO_DIR / "smoke/desktop-ready.yaml"])
    matrix = SCENARIO_DIR.parent / "docs/SCENARIO-MATRIX.md"
    monkeypatch.setattr(cli, "generate_matrix", lambda **kwargs: matrix.read_text(encoding="utf-8"))
    monkeypatch.setattr(QAState, "current_image", lambda self: pytest.fail("unexpected image lookup"))
    monkeypatch.setattr(runner, "run", lambda *a, **kw: pytest.fail("unexpected VM run"))
    with patch("hornero_qa.cli.subprocess.run") as guard:
        guard.return_value.returncode = guard_status
        assert main(["check"]) == guard_status
    guard.assert_called_once()
    assert Path(guard.call_args.args[0][1]).name == "check-evidence-bloat.py"
    out = capsys.readouterr().out
    assert "ok  smoke/desktop-ready" in out
    assert "scenario matrix is current" in out


def test_check_rejects_invalid_scenario(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    invalid = tmp_path / "invalid.yaml"
    invalid.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(cli, "discover", lambda: [invalid])
    assert main(["check"]) == 1
    assert "invalid.yaml" in capsys.readouterr().out


def test_check_rejects_missing_anchor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "discover", lambda: [SCENARIO_DIR / "bars/rail-activewindow-hover.yaml"])
    monkeypatch.setattr(runner, "ANCHORS_DIR", tmp_path)
    assert main(["check"]) == 1
    assert "has no anchors/" in capsys.readouterr().out


def test_check_rejects_stale_matrix(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "discover", lambda: [])
    monkeypatch.setattr(cli, "generate_matrix", lambda **kwargs: "changed")
    assert main(["check"]) == 1
    assert "scenario matrix is stale" in capsys.readouterr().err
