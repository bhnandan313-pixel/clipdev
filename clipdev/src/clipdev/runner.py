from __future__ import annotations

import re
import shutil
import subprocess
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

ANSI_RE = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"
)


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text)


@dataclass(slots=True)
class CommandResult:
    cmd: list[str]
    exit_code: int | None
    output: str
    duration_s: float
    timed_out: bool = False
    not_found: bool = False
    error: str | None = None

    @property
    def ok(self) -> bool:
        return (
            self.exit_code == 0
            and not self.timed_out
            and not self.not_found
            and self.error is None
        )


def _resolve_executable(executable: str, cwd: Path) -> str | None:
    if "/" in executable or "\\" in executable:
        candidate = Path(executable)
        if not candidate.is_absolute():
            candidate = cwd / candidate
        return shutil.which(str(candidate))
    return shutil.which(executable)


def _decode_output(raw: str | bytes | None) -> str:
    if raw is None:
        return ""
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace")
    return raw


def run_command(
    cmd: Sequence[str],
    cwd: Path,
    *,
    timeout_s: float = 300.0,
) -> CommandResult:
    argv = list(cmd)
    if not argv:
        raise ValueError("Command list must not be empty.")

    resolved = _resolve_executable(argv[0], cwd)
    if resolved is None:
        return CommandResult(
            cmd=argv,
            exit_code=None,
            output="",
            duration_s=0.0,
            not_found=True,
            error=f"Executable not found: {argv[0]}",
        )

    start = time.monotonic()
    try:
        proc = subprocess.run(
            [resolved, *argv[1:]],
            cwd=cwd,
            shell=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        elapsed = time.monotonic() - start
        return CommandResult(
            cmd=argv,
            exit_code=None,
            output=strip_ansi(_decode_output(exc.output)),
            duration_s=elapsed,
            timed_out=True,
            error=f"Command timed out after {timeout_s:.1f}s.",
        )
    except OSError as exc:
        elapsed = time.monotonic() - start
        return CommandResult(
            cmd=argv,
            exit_code=None,
            output="",
            duration_s=elapsed,
            not_found=isinstance(exc, FileNotFoundError),
            error=str(exc),
        )

    elapsed = time.monotonic() - start
    return CommandResult(
        cmd=argv,
        exit_code=proc.returncode,
        output=strip_ansi(proc.stdout or ""),
        duration_s=elapsed,
    )
