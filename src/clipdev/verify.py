from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from rich.console import Console

from .config import ClipdevConfig
from .parsers import ParsedError, parse_error_output
from .runner import CommandResult, run_command


@dataclass(slots=True)
class VerifyOutcome:
    ran: bool
    result: CommandResult | None = None
    parsed_error: ParsedError | None = None
    rolled_back: bool = False
    rollback_error: str | None = None
    skipped_reason: str | None = None

    @property
    def ok(self) -> bool:
        return not self.ran or (self.result is not None and self.result.ok)


def resolve_verify_command(cfg: ClipdevConfig, target: str) -> list[str]:
    mapping = {
        "build": cfg.build_cmd,
        "test": cfg.test_cmd,
        "lint": cfg.lint_cmd,
    }
    if target not in mapping:
        raise ValueError(f"Unknown verify target: {target!r}.")
    return list(mapping[target])


def run_post_apply_verification(
    repo_root: Path,
    cfg: ClipdevConfig,
    *,
    target: str = "test",
    verify_override: bool | None = None,
    rollback_on_fail: bool = False,
    rollback_fn: Callable[[], str | None] | None = None,
    console: Console | None = None,
    timeout_s: float = 300.0,
) -> VerifyOutcome:
    out = console or Console()
    should_run = (
        cfg.verify_after_apply if verify_override is None else verify_override
    )
    if not should_run:
        return VerifyOutcome(ran=False, skipped_reason="disabled")

    cmd = resolve_verify_command(cfg, target)
    if not cmd:
        out.print(
            f"[dim]No command configured for verify target '{target}'; "
            "skipping verification.[/dim]"
        )
        return VerifyOutcome(ran=False, skipped_reason="no command configured")

    result = run_command(cmd, cwd=repo_root, timeout_s=timeout_s)
    cmd_str = " ".join(cmd)

    if result.not_found or (result.error and not result.timed_out):
        out.print(f"[red]VERIFY ERROR: {result.error}[/red]")
        if rollback_on_fail:
            out.print(
                "[dim]Rollback skipped because the verify command did not run.[/dim]"
            )
        return VerifyOutcome(ran=True, result=result)

    if result.ok:
        out.print(f"[green]VERIFY PASS ({result.duration_s:.2f}s): {cmd_str}[/green]")
        return VerifyOutcome(ran=True, result=result)

    out.print(
        f"[yellow]VERIFY FAIL (exit={result.exit_code}, "
        f"{result.duration_s:.2f}s): {cmd_str}[/yellow]"
    )
    parsed = parse_error_output(
        result.output,
        repo_root,
        project_type=cfg.project_type,
        max_error_lines=cfg.max_error_lines,
    )
    if parsed.excerpt:
        preview_lines = parsed.excerpt.splitlines()[:20]
        out.print("\n".join(preview_lines))

    outcome = VerifyOutcome(ran=True, result=result, parsed_error=parsed)
    if rollback_on_fail and rollback_fn is not None:
        try:
            msg = rollback_fn()
            outcome.rolled_back = True
            out.print(f"[yellow]{msg or 'Rolled back checkpoint.'}[/yellow]")
        except (OSError, RuntimeError, ValueError) as exc:
            outcome.rollback_error = str(exc)
            out.print(f"[red]Rollback failed: {exc}[/red]")
    else:
        out.print(
            f"[dim]Run 'clipdev fix --target {target}' to bundle this failure.[/dim]"
        )
    return outcome
