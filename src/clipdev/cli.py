import argparse
import hashlib
import math
import sys
import time
from collections.abc import Sequence
from pathlib import Path

from rich.console import Console
from rich.table import Table

from .bundle import build_bundle, collect_git_diff, deliver_bundle
from .checkpoint import (
    diff_checkpoint,
    find_repo_root,
    gc_checkpoints,
    list_checkpoints,
    repository_lock,
    undo_checkpoint,
)
from .config import load_config, write_config
from .detect import detect_project_config
from .doctor import render_doctor_report, run_doctor
from .edits import ApplyResult, apply_patch, has_patch_markers
from .errors import ClipdevError, GitError
from .parsers import parse_error_output
from .runner import run_command
from .transport import (
    ClipboardTransport,
    PyperclipTransport,
    TrackedClipboardTransport,
    TransportUnavailableError,
    has_clipdev_fence,
)
from .verify import VerifyOutcome, run_post_apply_verification


def _positive_float(value: str) -> float:
    try:
        number = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a positive number") from exc
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError("must be a positive number")
    return number


def _positive_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a positive integer") from exc
    if number <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


def _nonnegative_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a non-negative integer") from exc
    if number < 0:
        raise argparse.ArgumentTypeError("must be a non-negative integer")
    return number


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="clipdev")
    commands = parser.add_subparsers(dest="command", required=True)

    apply_command = commands.add_parser("apply", help="Apply a patch from a file, stdin, or clipboard.")
    source = apply_command.add_mutually_exclusive_group(required=True)
    source.add_argument("--file", type=Path, help="Read the patch from a UTF-8 file.")
    source.add_argument("--stdin", action="store_true", help="Read the patch from standard input.")
    source.add_argument("--clipboard", action="store_true", help="Read the patch from the clipboard.")
    apply_command.add_argument("--dry-run", action="store_true", help="Validate without writing files.")
    apply_command.add_argument(
        "--allow-shrink",
        action="store_true",
        help="Allow whole-file replacements that remove more than 60% of a file.",
    )
    apply_command.add_argument(
        "--verify",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Run the configured check after applying the patch.",
    )
    apply_command.add_argument(
        "--verify-target", choices=("build", "test", "lint"), default="test"
    )
    apply_command.add_argument("--rollback-on-fail", action="store_true")

    watch_command = commands.add_parser("watch", help="Watch the clipboard for patches.")
    watch_command.add_argument("--interval", type=_positive_float, default=0.3)
    watch_command.add_argument("--allow-shrink", action="store_true")
    watch_command.add_argument(
        "--verify",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Run the configured check after applying each patch.",
    )
    watch_command.add_argument(
        "--verify-target", choices=("build", "test", "lint"), default="test"
    )
    watch_command.add_argument("--rollback-on-fail", action="store_true")

    undo_command = commands.add_parser("undo", help="Safely undo a Clipdev checkpoint.")
    undo_command.add_argument("--id", type=_positive_int)
    undo_command.add_argument("--force", action="store_true")

    gc_command = commands.add_parser("gc", help="Remove old Clipdev checkpoints.")
    gc_command.add_argument("--keep", type=_nonnegative_int, default=50)

    init_command = commands.add_parser(
        "init", help="Detect stack and write .clipdev.toml"
    )
    init_command.add_argument(
        "--force", action="store_true", help="Overwrite existing .clipdev.toml"
    )

    pack_command = commands.add_parser(
        "pack", help="Bundle files into a clipboard prompt"
    )
    pack_command.add_argument("paths", nargs="*", help="Files or directories to include")
    pack_command.add_argument("--task", default=None, help="Task description for the assistant")
    pack_command.add_argument("--yes", action="store_true", help="Skip confirmation prompt")
    pack_command.add_argument("--dry-run", action="store_true", help="Show manifest only")
    pack_command.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Write prompt to file instead of clipboard",
    )
    pack_command.add_argument(
        "--diff", action="store_true", help="Bundle a Git diff instead of full context."
    )
    pack_command.add_argument(
        "--staged", action="store_true", help="Use the staged diff with --diff."
    )
    pack_command.add_argument("--ref", help="Compare against a Git ref with --diff.")

    fix_command = commands.add_parser(
        "fix", help="Run build/test/lint and pack errors on failure"
    )
    fix_command.add_argument(
        "--target", choices=("build", "test", "lint"), default="test"
    )
    fix_command.add_argument("--task", default=None, help="Optional extra guidance")
    fix_command.add_argument("--yes", action="store_true", help="Skip confirmation prompt")
    fix_command.add_argument("--dry-run", action="store_true", help="Show manifest only")
    fix_command.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Write prompt to file instead of clipboard",
    )
    fix_command.add_argument(
        "--cmd",
        nargs=argparse.REMAINDER,
        default=None,
        help="Override command (place clipdev flags before --cmd)",
    )

    log_command = commands.add_parser("log", help="List Clipdev checkpoints.")
    log_command.add_argument("--limit", type=_nonnegative_int, default=20)

    diff_command = commands.add_parser("diff", help="Show a checkpoint's changes.")
    diff_command.add_argument("checkpoint_id", nargs="?", type=int)

    doctor_command = commands.add_parser(
        "doctor",
        help="Check environment, config, commands, and repo hygiene",
    )
    doctor_command.add_argument(
        "--strict",
        action="store_true",
        help="Treat warnings as failures (exit 1)",
    )

    mcp_command = commands.add_parser("mcp", help="Run the optional MCP sidecar server.")
    mcp_command.add_argument("--transport", choices=("stdio", "http"), default="stdio")
    mcp_command.add_argument("--host", default="127.0.0.1")
    mcp_command.add_argument("--port", type=int, default=8765)
    mcp_command.add_argument("--allowed-host", action="append", default=[])
    mcp_command.add_argument("--allow-remote-bind", action="store_true")
    mcp_command.add_argument(
        "--approval", choices=("terminal", "tty", "host"), default=None
    )
    mcp_command.add_argument("--lock-test", action="append", default=[])
    mcp_command.add_argument("--allow-protected", action="store_true")
    mcp_command.add_argument("--idle-timeout", type=_nonnegative_int, default=1800)
    mcp_command.add_argument("--approval-timeout", type=_positive_int, default=120)
    return parser


def _read_patch(args: argparse.Namespace, transport: ClipboardTransport) -> str:
    if args.file is not None:
        try:
            return args.file.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            raise ClipdevError(f"Could not read patch file {args.file}: {exc}") from exc
    if args.stdin:
        try:
            return sys.stdin.read()
        except (OSError, UnicodeError) as exc:
            raise ClipdevError(f"Could not read patch from stdin: {exc}") from exc
    return transport.read()


def _print_apply_result(console: Console, result: ApplyResult) -> None:
    if result.ignored:
        console.print("[dim]Ignored outgoing prompt sentinel.[/dim]")
    elif not result.paths:
        console.print("[dim]No patch blocks found; no files changed.[/dim]")
    elif result.dry_run:
        console.print(
            f"[yellow]Dry run:[/yellow] validated {len(result.paths)} file(s): "
            + ", ".join(result.paths)
        )
    else:
        console.print(
            f"[green]Applied checkpoint {result.checkpoint_id}[/green] "
            f"to {len(result.paths)} file(s): " + ", ".join(result.paths)
        )


def _watch(
    transport: ClipboardTransport,
    *,
    interval: float = 0.3,
    allow_shrink: bool = False,
    cwd: Path | None = None,
    console: Console | None = None,
    sleep_fn=None,
    verify_override: bool | None = None,
    verify_target: str = "test",
    rollback_on_fail: bool = False,
) -> None:
    console = console or Console()
    tracked = (
        transport
        if isinstance(transport, TrackedClipboardTransport)
        else TrackedClipboardTransport(transport)
    )
    last_seen_sha256 = hashlib.sha256(tracked.read().encode("utf-8")).hexdigest()
    console.print("[green]Watching clipboard for Clipdev patches. Press Ctrl+C to stop.[/green]")
    sleeper = sleep_fn or time.sleep
    while True:
        sleeper(interval)
        try:
            text = tracked.read()
        except ClipdevError as exc:
            console.print(f"[red]Clipboard error:[/red] {exc}")
            continue
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        if digest == last_seen_sha256:
            continue
        last_seen_sha256 = digest
        if digest in tracked.written_hashes:
            continue
        if not has_patch_markers(text) and not has_clipdev_fence(text):
            continue
        try:
            result = apply_patch(text, cwd=cwd, allow_shrink=allow_shrink)
        except (ClipdevError, OSError) as exc:
            console.print(f"[red]Patch rejected:[/red] {exc}")
            continue
        _print_apply_result(console, result)
        if result.checkpoint_id is not None:
            _verify_checkpoint(
                result.checkpoint_id,
                cwd or find_repo_root(),
                verify_override=verify_override,
                verify_target=verify_target,
                rollback_on_fail=rollback_on_fail,
                console=console,
            )


def _run(args: argparse.Namespace, console: Console, transport: ClipboardTransport) -> int:
    if args.command == "mcp":
        from .mcp_server import McpServerOptions, run_mcp_server

        approval = args.approval or (
            "terminal" if args.transport == "http" else "tty"
        )
        return run_mcp_server(
            McpServerOptions(
                repo_root=find_repo_root(),
                transport=args.transport,
                host=args.host,
                port=args.port,
                allowed_hosts=tuple(args.allowed_host),
                allow_remote_bind=args.allow_remote_bind,
                approval=approval,
                locked_tests=tuple(args.lock_test),
                allow_protected=args.allow_protected,
                idle_timeout=args.idle_timeout,
                approval_timeout=args.approval_timeout,
            )
        )

    if args.command == "apply":
        text = _read_patch(args, transport)
        result = apply_patch(
            text,
            allow_shrink=args.allow_shrink,
            dry_run=args.dry_run,
        )
        _print_apply_result(console, result)
        if result.checkpoint_id is not None:
            outcome = _verify_checkpoint(
                result.checkpoint_id,
                find_repo_root(),
                verify_override=args.verify,
                verify_target=args.verify_target,
                rollback_on_fail=args.rollback_on_fail,
                console=console,
            )
            if not outcome.ok:
                return 1
        return 0

    if args.command == "doctor":
        try:
            root = find_repo_root()
        except ClipdevError:
            root = Path.cwd()
        return _cmd_doctor(args, root, console)

    root = find_repo_root()
    if args.command == "init":
        return _cmd_init(args, root, console)
    if args.command == "pack":
        return _cmd_pack(args, root, console)
    if args.command == "fix":
        return _cmd_fix(args, root, console)
    if args.command == "watch":
        try:
            _watch(
                transport,
                interval=args.interval,
                allow_shrink=args.allow_shrink,
                cwd=root,
                console=console,
                verify_override=args.verify,
                verify_target=args.verify_target,
                rollback_on_fail=args.rollback_on_fail,
            )
        except KeyboardInterrupt:
            console.print("\n[dim]Stopped watching.[/dim]")
        return 0
    if args.command == "undo":
        with repository_lock(root):
            checkpoint_id, paths = undo_checkpoint(root, args.id, args.force)
        console.print(
            f"[green]Undid checkpoint {checkpoint_id}[/green] for "
            f"{len(paths)} file(s): " + ", ".join(paths)
        )
        return 0
    if args.command == "gc":
        with repository_lock(root):
            removed = gc_checkpoints(root, args.keep)
        console.print(
            f"Removed {len(removed)} checkpoint(s)."
            if removed
            else "No checkpoints needed pruning."
        )
        return 0
    if args.command == "log":
        checkpoints = list_checkpoints(root, limit=args.limit)
        if not checkpoints:
            console.print("No checkpoints found.")
            return 0
        table = Table(title="Clipdev checkpoints")
        table.add_column("ID", justify="right")
        table.add_column("Timestamp")
        table.add_column("Files", justify="right")
        table.add_column("Paths")
        for checkpoint in checkpoints:
            table.add_row(
                str(checkpoint.id),
                checkpoint.timestamp or "",
                str(checkpoint.file_count),
                ", ".join(checkpoint.paths),
            )
        console.print(table)
        return 0
    if args.command == "diff":
        text = diff_checkpoint(root, args.checkpoint_id)
        console.print(text, markup=False) if text else console.print("No differences.")
        return 0
    raise GitError(f"Unsupported command: {args.command}")


def _undo_for_verification(repo_root: Path, checkpoint_id: int) -> str:
    try:
        with repository_lock(repo_root):
            undone_id, paths = undo_checkpoint(repo_root, checkpoint_id)
    except ClipdevError as exc:
        raise RuntimeError(str(exc)) from exc
    return f"Rolled back checkpoint {undone_id} ({len(paths)} file(s))."


def _cmd_doctor(args: argparse.Namespace, repo_root: Path, console: Console) -> int:
    report = run_doctor(repo_root)
    render_doctor_report(report, console)
    if report.has_failures or (args.strict and report.has_warnings):
        return 1
    return 0


def _verify_checkpoint(
    checkpoint_id: int,
    repo_root: Path,
    *,
    verify_override: bool | None,
    verify_target: str,
    rollback_on_fail: bool,
    console: Console,
) -> VerifyOutcome:
    cfg = load_config(repo_root)
    return run_post_apply_verification(
        repo_root,
        cfg,
        target=verify_target,
        verify_override=verify_override,
        rollback_on_fail=rollback_on_fail,
        rollback_fn=lambda: _undo_for_verification(repo_root, checkpoint_id),
        console=console,
    )


def _cmd_init(args: argparse.Namespace, repo_root: Path, console: Console) -> int:
    cfg = detect_project_config(repo_root)
    try:
        path = write_config(repo_root, cfg, force=args.force)
    except FileExistsError as exc:
        console.print(f"[red]{exc}[/red]")
        return 1
    console.print(f"[green]Wrote {path} (project_type={cfg.project_type})[/green]")
    return 0


def _cmd_pack(args: argparse.Namespace, repo_root: Path, console: Console) -> int:
    try:
        if (args.staged or args.ref is not None) and not args.diff:
            raise ValueError("--staged and --ref require --diff.")
        cfg = load_config(repo_root)
        requested_paths = args.paths
        diff_text = None
        diff_label = "Diff"
        pre_skipped = ()
        task = args.task
        if args.diff:
            diff_res = collect_git_diff(
                repo_root,
                cfg,
                staged=args.staged,
                ref=args.ref,
                filter_paths=args.paths,
            )
            if not diff_res.diff_text:
                if diff_res.skipped:
                    for skipped in diff_res.skipped:
                        console.print(f"[yellow]Skipped {skipped.path}:[/yellow] {skipped.reason}")
                    return 1
                console.print("No changes found in git diff.")
                return 0
            requested_paths = diff_res.existing_safe_paths
            diff_text = diff_res.diff_text
            diff_label = diff_res.label
            pre_skipped = diff_res.skipped
            task = task or "Review the diff and suggest or apply improvements."
        bundle = build_bundle(
            repo_root,
            cfg,
            requested_paths=requested_paths,
            task=task,
            diff_text=diff_text,
            diff_label=diff_label,
            pre_skipped=pre_skipped,
        )
        deliver_bundle(
            bundle,
            console=console,
            yes=args.yes,
            dry_run=args.dry_run,
            out_path=args.out,
        )
    except (ValueError, RuntimeError, TransportUnavailableError) as exc:
        console.print(f"[red]{exc}[/red]")
        return 1
    return 0


def _cmd_fix(args: argparse.Namespace, repo_root: Path, console: Console) -> int:
    try:
        cfg = load_config(repo_root)
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        return 1

    if args.cmd is not None:
        cmd = list(args.cmd)
        if cmd and cmd[0] == "--":
            cmd = cmd[1:]
    else:
        cmd = {
            "build": cfg.build_cmd,
            "test": cfg.test_cmd,
            "lint": cfg.lint_cmd,
        }[args.target]

    if not cmd:
        console.print(
            f"[red]No command configured for target '{args.target}'. "
            "Run 'clipdev init' or pass --cmd.[/red]"
        )
        return 1

    result = run_command(cmd, cwd=repo_root)
    if result.not_found or result.error and not result.timed_out:
        console.print(f"[red]{result.error}[/red]")
        return 1

    if result.ok:
        console.print(f"[green]PASS ({result.duration_s:.2f}s): {' '.join(cmd)}[/green]")
        return 0

    console.print(
        f"[yellow]FAIL (exit={result.exit_code}, {result.duration_s:.2f}s): "
        f"{' '.join(cmd)}[/yellow]"
    )
    parsed = parse_error_output(
        result.output,
        repo_root,
        project_type=cfg.project_type,
        max_error_lines=cfg.max_error_lines,
    )
    try:
        bundle = build_bundle(
            repo_root,
            cfg,
            task=args.task or f"Fix the failing `{args.target}` command.",
            parsed_error=parsed,
            command_str=" ".join(cmd),
            exit_code=result.exit_code,
        )
        deliver_bundle(
            bundle,
            console=console,
            yes=args.yes,
            dry_run=args.dry_run,
            out_path=args.out,
        )
    except (ValueError, RuntimeError, TransportUnavailableError) as exc:
        console.print(f"[red]{exc}[/red]")
        return 1
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    console = Console()
    transport = PyperclipTransport()
    try:
        return _run(args, console, transport)
    except ClipdevError as exc:
        console.print(f"[red]Error:[/red] {exc}", stderr=True)
        return 1
    except ValueError as exc:
        console.print(f"[red]Error:[/red] {exc}", stderr=True)
        return 1
    except OSError as exc:
        console.print(f"[red]Error:[/red] {exc}", stderr=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())