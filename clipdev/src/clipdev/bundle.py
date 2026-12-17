from __future__ import annotations

import fnmatch
import re
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from rich.console import Console
from rich.table import Table

from .config import ClipdevConfig
from .parsers import ParsedError
from .transport import ClipboardTransport, PyperclipTransport

PROMPT_SENTINEL = "<!-- clipdev:prompt -->"

SECRET_FILE_PATTERNS: tuple[str, ...] = (
    ".env*",
    "*.key",
    "*.pem",
    "*.keystore",
    "*.jks",
    "*.p12",
    "*.pfx",
    "local.properties",
    "credentials*",
    "secrets*",
    "*id_rsa*",
    "*id_ed25519*",
    "google-services.json",
    "*.tfstate",
    "*.tfstate.*",
)

EXCLUDED_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".clipdev",
        "node_modules",
        "build",
        "dist",
        ".gradle",
        ".venv",
        "venv",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        "target",
        ".next",
        "coverage",
    }
)


@dataclass(slots=True)
class BundleFile:
    path: str
    content: str
    lines: int
    bytes_count: int


@dataclass(slots=True)
class SkippedFile:
    path: str
    reason: str


@dataclass(slots=True)
class BundleResult:
    prompt: str
    included: list[BundleFile]
    skipped: list[SkippedFile]
    total_bytes: int


def get_exclusion_reason(
    rel_posix: str,
    extra_globs: Sequence[str] = (),
) -> str | None:
    if (
        not rel_posix
        or "\x00" in rel_posix
        or "\\" in rel_posix
        or rel_posix.startswith("/")
        or rel_posix.endswith("/")
        or re.match(r"^[A-Za-z]:", rel_posix)
    ):
        return "unsafe path"

    parts = rel_posix.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        return "unsafe path"

    for part in parts[:-1]:
        if part.lower() in EXCLUDED_DIRS:
            return f"excluded dir ({part}/)"

    name_lower = parts[-1].lower()
    for pattern in SECRET_FILE_PATTERNS:
        if fnmatch.fnmatchcase(name_lower, pattern):
            return f"secret pattern ({pattern})"

    rel_lower = rel_posix.lower()
    for glob in extra_globs:
        pat = glob.lower()
        if fnmatch.fnmatchcase(rel_lower, pat) or fnmatch.fnmatchcase(name_lower, pat):
            return f"exclude_globs ({glob})"

    return None


def _check_safe_existing_file(repo_root: Path, rel_posix: str) -> Path | str:
    root_real = repo_root.resolve()
    parts = rel_posix.split("/")
    current = repo_root
    for part in parts[:-1]:
        current = current / part
        if current.is_symlink():
            return "symlink parent"
        if not current.exists():
            return "missing"

    target = current / parts[-1]
    if target.is_symlink():
        return "symlink"
    if not target.is_file():
        return "missing"

    try:
        target.resolve().relative_to(root_real)
    except (OSError, ValueError):
        return "escapes repo root"

    return target


def list_repo_files(repo_root: Path) -> list[str]:
    proc = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
        cwd=repo_root,
        shell=False,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git ls-files failed: {err}")
    entries = proc.stdout.decode("utf-8", errors="replace").split("\x00")
    return [entry for entry in entries if entry]


def _normalize_requested_path(raw: str, repo_root: Path) -> str | None:
    cleaned = raw.strip().replace("\\", "/")
    if not cleaned or "\x00" in cleaned:
        return None
    if cleaned == ".":
        return "."
    candidate = Path(cleaned)
    root_real = repo_root.resolve()
    try:
        if candidate.is_absolute():
            return candidate.resolve().relative_to(root_real).as_posix()
        joined = Path(*[p for p in cleaned.split("/") if p not in {"", "."}])
        if not joined.parts:
            return "."
        if ".." in joined.parts:
            return None
        return joined.as_posix()
    except (OSError, ValueError):
        return None


def _max_backtick_run(text: str) -> int:
    return max((len(match.group(0)) for match in re.finditer(r"`+", text)), default=0)


def _format_output_instructions(outer_len: int) -> str:
    return (
        "## Output format rules (follow literally)\n"
        f"- Wrap your ENTIRE patch in ONE outer fenced code block opened and closed "
        f"with exactly {outer_len} backticks and tagged `clipdev` on the opening line. "
        "Do not emit any other `clipdev` fence anywhere in your reply.\n"
        "- Inside that outer block, put NO `# ` prefix before file paths and NO blank "
        "line between a file path and its marker line.\n"
        "- For edits to existing files (or empty SEARCH for a new file), write the "
        "bare relative POSIX path on its own line, then immediately the exact "
        "7-character markers `<<<<<<< SEARCH`, `=======`, and `>>>>>>> REPLACE` "
        "(no spaces between angle brackets, exact original text, no fuzzy edits).\n"
        "- For new files or full rewrites, write the bare relative POSIX path on its "
        "own line, then immediately a `whole` fenced block whose backtick count is "
        "strictly larger than any backtick run inside that file (at least 4 backticks "
        "if the file contains triple backticks).\n"
        "- Never emit standalone elision lines (`...`, `// ... existing code ...`)."
    )


def build_bundle(
    repo_root: Path,
    cfg: ClipdevConfig,
    *,
    requested_paths: Sequence[str] = (),
    task: str | None = None,
    parsed_error: ParsedError | None = None,
    command_str: str | None = None,
    exit_code: int | None = None,
) -> BundleResult:
    repo_files = list_repo_files(repo_root)
    candidates: list[str] = []
    skipped: list[SkippedFile] = []
    seen: set[str] = set()

    def push_candidate(path: str) -> None:
        if path not in seen:
            seen.add(path)
            candidates.append(path)

    if requested_paths:
        for raw_req in requested_paths:
            norm = _normalize_requested_path(raw_req, repo_root)
            if norm is None:
                skipped.append(SkippedFile(path=raw_req, reason="unsafe path"))
                continue
            if norm == ".":
                for f in repo_files:
                    push_candidate(f)
                continue
            matched = [f for f in repo_files if f == norm or f.startswith(norm + "/")]
            if matched:
                for f in matched:
                    push_candidate(f)
            else:
                dir_reason = get_exclusion_reason(f"{norm}/_", cfg.exclude_globs)
                if dir_reason and dir_reason.startswith("excluded dir"):
                    skipped.append(SkippedFile(path=norm, reason=dir_reason))
                else:
                    push_candidate(norm)
    elif parsed_error is not None:
        for ref in parsed_error.refs:
            push_candidate(ref.path)
    else:
        for f in repo_files:
            push_candidate(f)

    included: list[BundleFile] = []
    total_bytes = 0

    for rel in candidates:
        reason = get_exclusion_reason(rel, cfg.exclude_globs)
        if reason is not None:
            skipped.append(SkippedFile(path=rel, reason=reason))
            continue

        checked = _check_safe_existing_file(repo_root, rel)
        if isinstance(checked, str):
            skipped.append(SkippedFile(path=rel, reason=checked))
            continue

        try:
            file_size = checked.stat().st_size
        except OSError as exc:
            skipped.append(SkippedFile(path=rel, reason=str(exc)))
            continue

        if file_size > cfg.max_file_bytes:
            skipped.append(
                SkippedFile(
                    path=rel,
                    reason=f"exceeds max_file_bytes ({file_size} > {cfg.max_file_bytes})",
                )
            )
            continue

        try:
            raw = checked.read_bytes()
        except OSError as exc:
            skipped.append(SkippedFile(path=rel, reason=str(exc)))
            continue

        if b"\x00" in raw:
            skipped.append(SkippedFile(path=rel, reason="binary file"))
            continue

        try:
            text = raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
        except UnicodeDecodeError:
            skipped.append(SkippedFile(path=rel, reason="non-utf8"))
            continue

        if total_bytes + len(raw) > cfg.max_bundle_bytes:
            skipped.append(
                SkippedFile(
                    path=rel,
                    reason=f"exceeds max_bundle_bytes ({cfg.max_bundle_bytes})",
                )
            )
            continue

        line_count = len(text.splitlines())
        included.append(
            BundleFile(path=rel, content=text, lines=line_count, bytes_count=len(raw))
        )
        total_bytes += len(raw)

    sections: list[str] = []
    if task:
        sections.append(f"## Task\n{task.strip()}")
    if parsed_error is not None:
        header = f"## Failure ({parsed_error.kind})"
        if command_str:
            header += f"\nCommand: `{command_str}`"
        if exit_code is not None:
            header += f" (exit {exit_code})"
        excerpt_fence = "`" * max(3, _max_backtick_run(parsed_error.excerpt) + 1)
        sections.append(
            f"{header}\n{excerpt_fence}text\n{parsed_error.excerpt}\n{excerpt_fence}"
        )

    if not requested_paths and parsed_error is None and repo_files:
        safe_listing = [
            f for f in repo_files if get_exclusion_reason(f, cfg.exclude_globs) is None
        ]
        if safe_listing:
            sections.append("## Repository files\n" + "\n".join(safe_listing))

    if included:
        file_blocks: list[str] = ["## Files"]
        for item in included:
            fence = "`" * max(3, _max_backtick_run(item.content) + 1)
            body = item.content if item.content.endswith("\n") else item.content + "\n"
            file_blocks.append(f"### {item.path}\n{fence}\n{body}{fence}")
        sections.append("\n\n".join(file_blocks))

    body_text = "\n\n".join(sections)
    content_backtick_runs = [_max_backtick_run(task or "")]
    content_backtick_runs.extend(_max_backtick_run(file.content) for file in included)
    if parsed_error is not None:
        content_backtick_runs.append(_max_backtick_run(parsed_error.excerpt))
    outer_len = max(5, max(content_backtick_runs, default=0) + 1)
    instructions = _format_output_instructions(outer_len)

    prompt = f"{PROMPT_SENTINEL}\n"
    if body_text:
        prompt += f"\n{body_text}\n"
    prompt += f"\n{instructions}\n"

    return BundleResult(
        prompt=prompt,
        included=included,
        skipped=skipped,
        total_bytes=total_bytes,
    )


def render_manifest(bundle: BundleResult, console: Console) -> None:
    table = Table(title=f"Context Manifest ({bundle.total_bytes} bytes included)")
    table.add_column("Included file", style="cyan")
    table.add_column("Lines", justify="right")
    table.add_column("Bytes", justify="right")
    for item in bundle.included:
        table.add_row(item.path, str(item.lines), str(item.bytes_count))
    if not bundle.included:
        table.add_row("(none)", "0", "0")
    console.print(table)

    if bundle.skipped:
        skip_table = Table(title=f"Skipped ({len(bundle.skipped)})")
        skip_table.add_column("Path", style="yellow")
        skip_table.add_column("Reason")
        for skipped in bundle.skipped:
            skip_table.add_row(skipped.path, skipped.reason)
        console.print(skip_table)


def deliver_bundle(
    bundle: BundleResult,
    *,
    console: Console | None = None,
    transport: ClipboardTransport | None = None,
    yes: bool = False,
    dry_run: bool = False,
    out_path: Path | None = None,
    input_fn: Callable[[str], str] = input,
) -> bool:
    out_console = console or Console()
    render_manifest(bundle, out_console)

    if dry_run:
        out_console.print("[dim]Dry run: nothing copied or written.[/dim]")
        return False

    if not yes:
        target_label = (
            f"Write prompt to {out_path}?"
            if out_path
            else "Copy prompt to clipboard?"
        )
        try:
            answer = input_fn(f"{target_label} [y/N]: ").strip().lower()
        except EOFError:
            answer = ""
        if answer not in {"y", "yes"}:
            out_console.print("Cancelled.")
            return False

    if out_path is not None:
        out_path.write_text(bundle.prompt, encoding="utf-8")
        out_console.print(f"[green]Prompt written to {out_path}[/green]")
        return True

    active_transport = transport if transport is not None else PyperclipTransport()
    active_transport.write(bundle.prompt)
    out_console.print("[green]Prompt copied to clipboard.[/green]")
    return True
