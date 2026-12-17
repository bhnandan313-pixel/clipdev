from __future__ import annotations

import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from rich.console import Console
from rich.table import Table

from .bundle import get_exclusion_reason
from .config import CONFIG_FILENAME, ClipdevConfig, load_config


@dataclass(frozen=True, slots=True)
class DoctorCheck:
    name: str
    status: str  # "ok", "warn", or "fail"
    detail: str


@dataclass(slots=True)
class DoctorReport:
    checks: list[DoctorCheck]

    @property
    def has_failures(self) -> bool:
        return any(check.status == "fail" for check in self.checks)

    @property
    def has_warnings(self) -> bool:
        return any(check.status == "warn" for check in self.checks)


def _resolve_executable(executable: str, cwd: Path) -> str | None:
    if "/" in executable or "\\" in executable:
        candidate = Path(executable)
        if not candidate.is_absolute():
            candidate = cwd / candidate
        return shutil.which(str(candidate))
    return shutil.which(executable)


def _run_git(repo_root: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", *args],
        cwd=repo_root,
        shell=False,
        capture_output=True,
        check=False,
    )


def _default_clipboard_probe() -> tuple[str, str]:
    try:
        import pyperclip
    except ImportError as exc:
        return ("fail", f"pyperclip not importable: {exc}")

    try:
        determine = getattr(pyperclip, "determine_clipboard", None)
        if callable(determine):
            copy_fn, paste_fn = determine()
            unavailable = getattr(pyperclip, "ClipboardUnavailable", None)
            if isinstance(unavailable, type) and (
                isinstance(copy_fn, unavailable) or isinstance(paste_fn, unavailable)
            ):
                return (
                    "warn",
                    "pyperclip installed, no clipboard backend available",
                )
            if any(
                type(candidate).__name__ == "ClipboardUnavailable"
                and type(candidate).__module__ == "pyperclip"
                for candidate in (copy_fn, paste_fn)
            ):
                return (
                    "warn",
                    "pyperclip installed, no clipboard backend available",
                )
            if callable(copy_fn) and callable(paste_fn):
                return ("ok", "pyperclip backend detected")
            return ("warn", "pyperclip returned no usable clipboard backend")

        is_available = getattr(pyperclip, "is_available", None)
        if callable(is_available) and not is_available():
            return (
                "warn",
                "pyperclip installed, no clipboard backend available",
            )
        return ("ok", "pyperclip importable")
    except (pyperclip.PyperclipException, OSError, RuntimeError) as exc:
        return ("warn", f"clipboard backend check failed: {exc}")


def _is_bytecode_path(rel_posix: str) -> bool:
    parts = rel_posix.split("/")
    return any(part == "__pycache__" for part in parts[:-1]) or rel_posix.endswith(
        (".pyc", ".pyo", ".pyd")
    )


def _format_sample(paths: list[str], limit: int = 5) -> str:
    shown = ", ".join(paths[:limit])
    extra = len(paths) - limit
    return f"{shown} (+{extra} more)" if extra > 0 else shown


def run_doctor(
    repo_root: Path,
    *,
    clipboard_probe: Callable[[], tuple[str, str]] | None = None,
) -> DoctorReport:
    checks: list[DoctorCheck] = []

    # 1. Python version
    ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    if sys.version_info >= (3, 12):  # noqa: UP036
        checks.append(DoctorCheck("python", "ok", f"Python {ver}"))
    else:
        checks.append(
            DoctorCheck("python", "fail", f"Python {ver} (requires >= 3.12)")
        )

    # 2. Clipboard backend (read-only check; never reads or modifies clipboard contents)
    probe = clipboard_probe or _default_clipboard_probe
    clip_status, clip_detail = probe()
    checks.append(DoctorCheck("clipboard", clip_status, clip_detail))

    # 3. Git binary & repository check
    git_exe = shutil.which("git")
    in_git_repo = False
    if git_exe is None:
        checks.append(DoctorCheck("git", "fail", "git executable not found on PATH"))
    else:
        try:
            ver_proc = _run_git(repo_root, "--version")
            git_ver = ver_proc.stdout.decode("utf-8", errors="replace").strip()
            root_proc = _run_git(repo_root, "rev-parse", "--show-toplevel")
            if root_proc.returncode == 0:
                in_git_repo = True
                top = root_proc.stdout.decode("utf-8", errors="replace").strip()
                checks.append(DoctorCheck("git", "ok", f"{git_ver} (repo: {top})"))
            else:
                checks.append(
                    DoctorCheck("git", "fail", f"{repo_root} is not a Git repository")
                )
        except OSError as exc:
            checks.append(DoctorCheck("git", "fail", f"Failed to run git: {exc}"))

    # 4. Configuration file (.clipdev.toml)
    cfg = ClipdevConfig()
    cfg_path = repo_root / CONFIG_FILENAME
    cfg_valid = False
    if not cfg_path.exists():
        checks.append(
            DoctorCheck(
                "config",
                "warn",
                f"{CONFIG_FILENAME} not found (using defaults; run 'clipdev init')",
            )
        )
    else:
        try:
            cfg = load_config(repo_root)
            cfg_valid = True
            checks.append(
                DoctorCheck(
                    "config",
                    "ok",
                    (
                        f"project_type={cfg.project_type}, "
                        f"verify_after_apply={cfg.verify_after_apply}"
                    ),
                )
            )
        except ValueError as exc:
            checks.append(DoctorCheck("config", "fail", str(exc)))

    # 5. Configured command executables
    if cfg_valid:
        cmd_entries = [
            ("build_cmd", cfg.build_cmd),
            ("test_cmd", cfg.test_cmd),
            ("lint_cmd", cfg.lint_cmd),
        ]
        if not any(cmd for _, cmd in cmd_entries):
            checks.append(
                DoctorCheck(
                    "commands",
                    "warn",
                    "no build_cmd, test_cmd, or lint_cmd configured",
                )
            )
        else:
            for name, cmd in cmd_entries:
                if not cmd:
                    checks.append(DoctorCheck(name, "ok", "not configured"))
                    continue
                resolved = _resolve_executable(cmd[0], repo_root)
                if resolved is None:
                    checks.append(
                        DoctorCheck(name, "fail", f"Executable not found: {cmd[0]}")
                    )
                else:
                    checks.append(
                        DoctorCheck(name, "ok", f"{' '.join(cmd)} -> {resolved}")
                    )

    # 6. Git-dependent hygiene checks (secrets, bytecode, checkpoints)
    if in_git_repo:
        tracked_proc = _run_git(repo_root, "ls-files", "--cached", "-z")
        if tracked_proc.returncode == 0:
            tracked = [
                entry
                for entry in tracked_proc.stdout.decode(
                    "utf-8", errors="replace"
                ).split("\x00")
                if entry
            ]
            secret_paths = [
                rel
                for rel in tracked
                if (reason := get_exclusion_reason(rel, cfg.exclude_globs))
                and reason.startswith("secret pattern")
            ]
            if secret_paths:
                checks.append(
                    DoctorCheck(
                        "tracked_secrets",
                        "warn",
                        (
                            f"{len(secret_paths)} tracked file(s) match secret "
                            f"patterns (still blocked in bundles): "
                            f"{_format_sample(secret_paths)}"
                        ),
                    )
                )
            else:
                checks.append(
                    DoctorCheck("tracked_secrets", "ok", "no tracked secret files")
                )

            pyc_paths = [rel for rel in tracked if _is_bytecode_path(rel)]
            if pyc_paths:
                checks.append(
                    DoctorCheck(
                        "tracked_bytecode",
                        "warn",
                        (
                            f"{len(pyc_paths)} tracked Python bytecode file(s): "
                            f"{_format_sample(pyc_paths)}"
                        ),
                    )
                )
            else:
                checks.append(
                    DoctorCheck("tracked_bytecode", "ok", "no tracked .pyc files")
                )

        refs_proc = _run_git(
            repo_root,
            "for-each-ref",
            "--format=%(refname)",
            "refs/clipdev/ckpt/",
        )
        if refs_proc.returncode == 0:
            refs = [
                line
                for line in refs_proc.stdout.decode(
                    "utf-8", errors="replace"
                ).splitlines()
                if line.strip()
            ]
            checks.append(
                DoctorCheck("checkpoints", "ok", f"{len(refs)} stored checkpoint(s)")
            )

    return DoctorReport(checks=checks)


def render_doctor_report(report: DoctorReport, console: Console) -> None:
    table = Table(title="clipdev doctor")
    table.add_column("Check", style="cyan")
    table.add_column("Status")
    table.add_column("Details")

    status_styles = {
        "ok": "[green]OK[/green]",
        "warn": "[yellow]WARN[/yellow]",
        "fail": "[red]FAIL[/red]",
    }
    for check in report.checks:
        table.add_row(
            check.name,
            status_styles.get(check.status, check.status),
            check.detail,
        )
    console.print(table)
