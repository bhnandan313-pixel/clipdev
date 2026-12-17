from __future__ import annotations

import ast
import fnmatch
import posixpath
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

_JS_IMPORT_RE = re.compile(
    r"""(?:import|export)\s+(?:[^'"]*?\s+from\s+)?['"](\.[^'"]+)['"]"""
    r"""|require\(\s*['"](\.[^'"]+)['"]\s*\)"""
)

_MAX_AUTO_IMPORTS = 10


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


@dataclass(slots=True)
class GitDiffResult:
    diff_text: str
    safe_paths: list[str]
    existing_safe_paths: list[str]
    skipped: list[SkippedFile]
    label: str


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


def _python_import_candidates(
    source: str,
    rel_posix: str,
    repo_files_set: set[str],
) -> list[str]:
    try:
        tree = ast.parse(source, filename=rel_posix)
    except (SyntaxError, ValueError):
        return []

    base_dir = Path(rel_posix).parent
    found: list[str] = []

    def try_module_parts(parts: list[str], root_dir: Path | None) -> None:
        clean = [p for p in parts if p]
        if not clean or any(p in {".", ".."} for p in clean):
            return
        prefixes: list[Path] = []
        if root_dir is not None:
            prefixes.append(root_dir)
        else:
            prefixes.extend([Path("."), Path("src")])
            if base_dir != Path("."):
                prefixes.append(base_dir)
        for prefix in prefixes:
            mod_path = prefix.joinpath(*clean)
            for candidate in (
                mod_path.with_suffix(".py").as_posix(),
                (mod_path / "__init__.py").as_posix(),
            ):
                if candidate in repo_files_set and candidate not in found:
                    found.append(candidate)

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                try_module_parts(alias.name.split("."), None)
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                anchor: Path | None = base_dir
                for _ in range(node.level - 1):
                    if anchor == Path("."):
                        anchor = None
                        break
                    anchor = anchor.parent
                if anchor is None:
                    continue
                mod_parts = node.module.split(".") if node.module else []
                if mod_parts:
                    try_module_parts(mod_parts, anchor)
                for alias in node.names:
                    if alias.name != "*":
                        try_module_parts([*mod_parts, alias.name], anchor)
            elif node.module:
                mod_parts = node.module.split(".")
                try_module_parts(mod_parts, None)
                for alias in node.names:
                    if alias.name != "*":
                        try_module_parts([*mod_parts, alias.name], None)

    return found


def _js_import_candidates(
    source: str,
    rel_posix: str,
    repo_files_set: set[str],
) -> list[str]:
    base_dir = Path(rel_posix).parent
    found: list[str] = []
    exts = (".ts", ".tsx", ".js", ".jsx", ".mts", ".cts", ".mjs", ".cjs")

    for match in _JS_IMPORT_RE.finditer(source):
        spec = match.group(1) or match.group(2)
        if not spec:
            continue
        norm_base = posixpath.normpath(
            spec if base_dir == Path(".") else f"{base_dir.as_posix()}/{spec}"
        )
        parts = norm_base.split("/")
        if norm_base.startswith("/") or ".." in parts:
            continue
        possible = [norm_base]
        if not Path(norm_base).suffix:
            for ext in exts:
                possible.append(norm_base + ext)
            for ext in exts:
                possible.append(f"{norm_base}/index{ext}")
        for candidate in possible:
            if candidate in repo_files_set and candidate not in found:
                found.append(candidate)

    return found


def _extract_local_imports(
    repo_root: Path,
    rel_posix: str,
    repo_files_set: set[str],
    cfg: ClipdevConfig,
) -> list[str]:
    if get_exclusion_reason(rel_posix, cfg.exclude_globs) is not None:
        return []
    checked = _check_safe_existing_file(repo_root, rel_posix)
    if isinstance(checked, str):
        return []
    try:
        if checked.stat().st_size > cfg.max_file_bytes:
            return []
        raw = checked.read_bytes()
    except OSError:
        return []
    if b"\x00" in raw:
        return []
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return []

    suffix = Path(rel_posix).suffix.lower()
    if suffix == ".py":
        return _python_import_candidates(text, rel_posix, repo_files_set)
    if suffix in {".ts", ".tsx", ".js", ".jsx", ".mts", ".cts", ".mjs", ".cjs"}:
        return _js_import_candidates(text, rel_posix, repo_files_set)
    return []


def _validate_git_ref(ref: str) -> str:
    cleaned = ref.strip()
    if (
        not cleaned
        or cleaned != ref
        or cleaned.startswith("-")
        or "\x00" in cleaned
    ):
        raise ValueError(f"Invalid git ref: {ref!r}.")
    return cleaned


def _has_symlink_parent(repo_root: Path, rel_posix: str) -> bool:
    current = repo_root
    for part in rel_posix.split("/")[:-1]:
        current = current / part
        if current.is_symlink():
            return True
        if not current.exists():
            return False
    return False


def collect_git_diff(
    repo_root: Path,
    cfg: ClipdevConfig,
    *,
    staged: bool = False,
    ref: str | None = None,
    filter_paths: Sequence[str] = (),
) -> GitDiffResult:
    if staged and ref is not None:
        raise ValueError("Cannot combine --staged and --ref.")

    base = ["git", "diff", "--no-ext-diff", "--no-color", "--no-renames"]
    label = "Diff (working tree)"
    if staged:
        base.append("--cached")
        label = "Diff (staged)"
    elif ref is not None:
        valid_ref = _validate_git_ref(ref)
        base.append(valid_ref)
        label = f"Diff (vs {valid_ref})"

    list_proc = subprocess.run(
        [*base, "--name-only", "-z"],
        cwd=repo_root,
        shell=False,
        capture_output=True,
        check=False,
    )
    if list_proc.returncode != 0:
        err = list_proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git diff failed: {err}")

    changed = [
        entry
        for entry in list_proc.stdout.decode("utf-8", errors="replace").split("\x00")
        if entry
    ]

    skipped: list[SkippedFile] = []
    if filter_paths:
        norms: list[str] = []
        for raw_req in filter_paths:
            norm = _normalize_requested_path(raw_req, repo_root)
            if norm is None:
                skipped.append(SkippedFile(path=raw_req, reason="unsafe path"))
            else:
                norms.append(norm)
        if not norms:
            return GitDiffResult(
                diff_text="",
                safe_paths=[],
                existing_safe_paths=[],
                skipped=skipped,
                label=label,
            )
        if "." not in norms:
            changed = [
                path
                for path in changed
                if any(path == norm or path.startswith(norm + "/") for norm in norms)
            ]

    safe_paths: list[str] = []
    existing_safe_paths: list[str] = []
    chunks: list[str] = []
    total_diff_bytes = 0

    for rel in changed:
        reason = get_exclusion_reason(rel, cfg.exclude_globs)
        if reason is not None:
            skipped.append(SkippedFile(path=rel, reason=reason))
            continue
        if _has_symlink_parent(repo_root, rel):
            skipped.append(SkippedFile(path=rel, reason="symlink parent"))
            continue

        checked = _check_safe_existing_file(repo_root, rel)
        if checked in {"symlink", "symlink parent", "escapes repo root"}:
            skipped.append(SkippedFile(path=rel, reason=str(checked)))
            continue

        diff_proc = subprocess.run(
            [*base, "--", rel],
            cwd=repo_root,
            shell=False,
            capture_output=True,
            check=False,
        )
        if diff_proc.returncode != 0:
            err = diff_proc.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"git diff failed for {rel}: {err}")

        raw_chunk = diff_proc.stdout
        if not raw_chunk:
            continue
        if b"\x00" in raw_chunk:
            skipped.append(SkippedFile(path=rel, reason="binary diff"))
            continue
        if len(raw_chunk) > cfg.max_file_bytes:
            skipped.append(
                SkippedFile(
                    path=rel,
                    reason=(
                        f"diff exceeds max_file_bytes "
                        f"({len(raw_chunk)} > {cfg.max_file_bytes})"
                    ),
                )
            )
            continue
        if total_diff_bytes + len(raw_chunk) > cfg.max_bundle_bytes:
            skipped.append(
                SkippedFile(
                    path=rel,
                    reason=f"diff exceeds max_bundle_bytes ({cfg.max_bundle_bytes})",
                )
            )
            continue

        try:
            text_chunk = raw_chunk.decode("utf-8")
        except UnicodeDecodeError:
            skipped.append(SkippedFile(path=rel, reason="non-utf8 diff"))
            continue

        chunks.append(text_chunk.rstrip("\n"))
        total_diff_bytes += len(raw_chunk)
        safe_paths.append(rel)
        if not isinstance(checked, str):
            existing_safe_paths.append(rel)

    return GitDiffResult(
        diff_text="\n\n".join(chunks),
        safe_paths=safe_paths,
        existing_safe_paths=existing_safe_paths,
        skipped=skipped,
        label=label,
    )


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
        "- For edits to existing files, write the "
        "bare relative POSIX path on its own line, then immediately the exact "
        "7-character markers `<<<<<<< SEARCH`, `=======`, and `>>>>>>> REPLACE` "
        "(no spaces between angle brackets, exact original text, no fuzzy edits).\n"
        "- Only emit `SEARCH/REPLACE` or `whole` edits for existing files whose "
        "full contents appear in `## Files` above. Never use empty `SEARCH` on an "
        "existing file—empty `SEARCH` is ONLY for creating brand-new files. If you "
        "need another existing file first, ask for it outside the patch block "
        "instead of guessing.\n"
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
    diff_text: str | None = None,
    diff_label: str = "Diff",
    pre_skipped: Sequence[SkippedFile] = (),
) -> BundleResult:
    repo_files = list_repo_files(repo_root)
    candidates: list[str] = []
    skipped: list[SkippedFile] = list(pre_skipped)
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
        repo_files_set = set(repo_files)
        for ref in parsed_error.refs:
            push_candidate(ref.path)
        extra_imports = 0
        for ref in parsed_error.refs:
            for imp_path in _extract_local_imports(
                repo_root, ref.path, repo_files_set, cfg
            ):
                if imp_path not in seen:
                    push_candidate(imp_path)
                    extra_imports += 1
                    if extra_imports >= _MAX_AUTO_IMPORTS:
                        break
            if extra_imports >= _MAX_AUTO_IMPORTS:
                break
    elif diff_text is not None:
        pass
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
    if diff_text:
        diff_fence = "`" * max(3, _max_backtick_run(diff_text) + 1)
        sections.append(
            f"## {diff_label}\n{diff_fence}diff\n{diff_text.rstrip()}\n{diff_fence}"
        )

    if not requested_paths and repo_files:
        safe_listing = [
            f for f in repo_files if get_exclusion_reason(f, cfg.exclude_globs) is None
        ][:200]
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
    if diff_text is not None:
        content_backtick_runs.append(_max_backtick_run(diff_text))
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
