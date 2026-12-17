from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import ModuleType

from rich.console import Console

from clipdev import cli
from clipdev.config import ClipdevConfig, write_config
from clipdev.doctor import (
    DoctorCheck,
    DoctorReport,
    _default_clipboard_probe,
    render_doctor_report,
    run_doctor,
)
from clipdev.errors import GitError


def test_clipboard_probe_prefers_usable_detected_backend(monkeypatch) -> None:
    fake_pyperclip = ModuleType("pyperclip")
    fake_pyperclip.PyperclipException = RuntimeError
    fake_pyperclip.determine_clipboard = lambda: (lambda text: None, lambda: "")
    fake_pyperclip.is_available = lambda: False
    monkeypatch.setitem(sys.modules, "pyperclip", fake_pyperclip)

    assert _default_clipboard_probe() == ("ok", "pyperclip backend detected")


def test_clipboard_probe_warns_for_unavailable_backend_instances(monkeypatch) -> None:
    fake_pyperclip = ModuleType("pyperclip")
    fake_pyperclip.PyperclipException = RuntimeError
    unavailable_type = type(
        "ClipboardUnavailable",
        (),
        {"__module__": "pyperclip", "__call__": lambda self, *args: None},
    )
    fake_pyperclip.determine_clipboard = lambda: (
        unavailable_type(),
        unavailable_type(),
    )
    monkeypatch.setitem(sys.modules, "pyperclip", fake_pyperclip)

    assert _default_clipboard_probe() == (
        "warn",
        "pyperclip installed, no clipboard backend available",
    )


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    return repo


def _ok_clipboard() -> tuple[str, str]:
    return ("ok", "test clipboard ready")


def test_doctor_healthy_repo(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    cfg = ClipdevConfig(
        project_type="python",
        test_cmd=[sys.executable, "-c", "pass"],
    )
    write_config(repo, cfg)
    (repo / "app.py").write_text("print('ok')\n", encoding="utf-8")
    _git(repo, "add", ".clipdev.toml", "app.py")
    _git(repo, "commit", "-m", "initial")

    report = run_doctor(repo, clipboard_probe=_ok_clipboard)
    assert not report.has_failures
    assert not report.has_warnings
    statuses = {check.name: check.status for check in report.checks}
    assert statuses["python"] == "ok"
    assert statuses["clipboard"] == "ok"
    assert statuses["git"] == "ok"
    assert statuses["config"] == "ok"
    assert statuses["test_cmd"] == "ok"
    assert statuses["tracked_secrets"] == "ok"
    assert statuses["tracked_bytecode"] == "ok"
    assert statuses["checkpoints"] == "ok"

    console = Console(record=True)
    render_doctor_report(report, console)
    rendered = console.export_text()
    assert "clipdev doctor" in rendered
    assert "OK" in rendered


def test_doctor_missing_config_warns_without_failing(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    report = run_doctor(repo, clipboard_probe=_ok_clipboard)
    assert not report.has_failures
    assert report.has_warnings
    cfg_check = next(check for check in report.checks if check.name == "config")
    assert cfg_check.status == "warn"


def test_doctor_invalid_config_and_missing_executable(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / ".clipdev.toml").write_text("not = [valid\n", encoding="utf-8")
    bad_report = run_doctor(repo, clipboard_probe=_ok_clipboard)
    assert bad_report.has_failures
    assert next(check for check in bad_report.checks if check.name == "config").status == "fail"

    write_config(
        repo,
        ClipdevConfig(
            project_type="python",
            test_cmd=["definitely-missing-clipdev-bin-xyz"],
        ),
        force=True,
    )
    missing_report = run_doctor(repo, clipboard_probe=_ok_clipboard)
    assert missing_report.has_failures
    test_check = next(check for check in missing_report.checks if check.name == "test_cmd")
    assert test_check.status == "fail"
    assert "definitely-missing-clipdev-bin-xyz" in test_check.detail


def test_doctor_warns_on_tracked_secret_and_bytecode_without_leaking(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path)
    (repo / ".env").write_text("SECRET=TOP_SECRET_VALUE\n", encoding="utf-8")
    (repo / "mod.pyc").write_bytes(b"\x00\x01\x02")
    _git(repo, "add", "-f", ".env", "mod.pyc")

    report = run_doctor(repo, clipboard_probe=_ok_clipboard)
    by_name = {check.name: check for check in report.checks}
    assert by_name["tracked_secrets"].status == "warn"
    assert ".env" in by_name["tracked_secrets"].detail
    assert "TOP_SECRET_VALUE" not in by_name["tracked_secrets"].detail
    assert by_name["tracked_bytecode"].status == "warn"
    assert "mod.pyc" in by_name["tracked_bytecode"].detail


def test_doctor_outside_git_repo_and_clipboard_failure(
    tmp_path: Path, monkeypatch
) -> None:
    non_repo = tmp_path / "plain"
    non_repo.mkdir()

    def fake_run_git(repo_root: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
        if args == ("--version",):
            return subprocess.CompletedProcess(
                ["git", *args], 0, b"git version test\n", b""
            )
        return subprocess.CompletedProcess(["git", *args], 128, b"", b"")

    monkeypatch.setattr("clipdev.doctor._run_git", fake_run_git)
    report = run_doctor(
        non_repo,
        clipboard_probe=lambda: ("fail", "backend unavailable"),
    )
    assert report.has_failures
    by_name = {check.name: check for check in report.checks}
    assert by_name["git"].status == "fail"
    assert by_name["clipboard"].status == "fail"


def test_doctor_cli_falls_back_outside_git_and_strict_fails_on_warnings(
    tmp_path: Path, monkeypatch
) -> None:
    non_repo = tmp_path / "plain"
    non_repo.mkdir()
    monkeypatch.chdir(non_repo)

    def fail_repo_discovery() -> Path:
        raise GitError("not a Git repository")

    report = DoctorReport([DoctorCheck("config", "warn", "using defaults")])
    roots: list[Path] = []

    def capture_doctor_root(root: Path) -> DoctorReport:
        roots.append(root)
        return report

    monkeypatch.setattr(cli, "find_repo_root", fail_repo_discovery)
    monkeypatch.setattr(cli, "run_doctor", capture_doctor_root)
    monkeypatch.setattr(cli, "render_doctor_report", lambda report, console: None)

    assert cli.main(["doctor", "--strict"]) == 1
    assert roots == [non_repo]
