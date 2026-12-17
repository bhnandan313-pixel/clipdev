import hashlib
import itertools
import re
import stat
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath

from .checkpoint import (
    create_checkpoint,
    find_repo_root,
    remove_checkpoint,
    repository_lock,
    save_manifest,
)
from .errors import GitError, PatchError
from .fileops import atomic_unlink, atomic_write

SEARCH_OPEN = "<<<<<<< SEARCH"
SEARCH_DIVIDER = "======="
REPLACE_CLOSE = ">>>>>>> REPLACE"
PROMPT_SENTINEL = "<!-- clipdev:prompt -->"
WHOLE_OPEN = re.compile(r"^(`{3,})whole[ \t]*$")
WHOLE_LIKE = re.compile(r"^`+.*\bwhole\b", re.IGNORECASE)
CLIPDEV_FENCE_RE = re.compile(r"^(`{3,})clipdev[ \t]*$")
ELISION_DESCRIPTION = re.compile(
    r"\b(?:existing code|rest unchanged|omitted|unchanged|elided|not shown)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class PatchBlock:
    path: str
    kind: str
    number: int
    search: str = ""
    replacement: str = ""


@dataclass(frozen=True)
class PatchDocument:
    blocks: tuple[PatchBlock, ...]
    ignored: bool = False


@dataclass(frozen=True)
class PreparedFile:
    relative_path: str
    path: Path
    existed: bool
    original_bytes: bytes
    mode: int | None
    final_bytes: bytes


@dataclass(frozen=True)
class ApplyResult:
    ignored: bool
    dry_run: bool
    checkpoint_id: int | None
    paths: tuple[str, ...]


def has_patch_markers(text: str) -> bool:
    return (
        PROMPT_SENTINEL in text
        or bool(re.search(r"(?m)^\s*(?:<{3,}|={3,}|>{3,})", text))
        or bool(re.search(r"(?m)^\s*`+.*\bwhole\b", text, re.IGNORECASE))
    )


def _looks_like_marker(line: str) -> bool:
    candidate = line.lstrip()
    return (
        bool(re.match(r"^(?:<{3,}|={3,}|>{3,})", candidate))
        or bool(WHOLE_LIKE.match(candidate))
    )


def _validate_elisions(body: str, block_number: int, role: str) -> None:
    for line_number, line in enumerate(body.split("\n"), start=1):
        stripped = line.strip()
        comment = stripped.startswith(("//", "#", "/*", "*"))
        comment_body = stripped.lstrip("/#* ").removesuffix("*/").strip()
        is_elision = bool(re.fullmatch(r"\.{3,}|…+", stripped))
        if comment:
            is_elision = is_elision or bool(
                re.fullmatch(r"\.{3,}(?:\s+.*)?|…+(?:\s+.*)?", comment_body)
            ) or bool(ELISION_DESCRIPTION.search(comment_body))
        if is_elision:
            raise PatchError(
                f"Block {block_number} {role} contains an elision on body line "
                f"{line_number}: {stripped!r}."
            )


def _path_line(lines: list[str], index: int, block_number: int) -> str:
    if index == 0:
        raise PatchError(f"Block {block_number} has no path line immediately above it.")
    value = lines[index - 1]
    if not value or value != value.strip():
        raise PatchError(f"Block {block_number} has an invalid path line immediately above it.")
    return value


def unwrap_clipdev_envelope(text: str) -> str:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if normalized.lstrip().startswith(PROMPT_SENTINEL):
        return normalized

    lines = normalized.splitlines(keepends=True)
    open_len: int | None = None
    start_idx: int | None = None
    blocks: list[str] = []

    for idx, raw_line in enumerate(lines):
        line = raw_line.rstrip("\n")
        if open_len is None:
            match = CLIPDEV_FENCE_RE.match(line)
            if match:
                open_len = len(match.group(1))
                start_idx = idx + 1
        elif re.fullmatch(rf"`{{{open_len}}}[ \t]*", line):
            assert start_idx is not None
            blocks.append("".join(lines[start_idx:idx]))
            open_len = None
            start_idx = None

    if open_len is not None:
        raise PatchError("Unclosed `clipdev` outer fence (reply appears truncated).")
    if len(blocks) > 1:
        raise PatchError(
            f"Found {len(blocks)} `clipdev` outer fences; expected at most 1."
        )
    if len(blocks) == 1:
        return blocks[0]
    return text


def parse_patch(text: str) -> PatchDocument:
    if text.strip().startswith(PROMPT_SENTINEL):
        return PatchDocument((), ignored=True)

    text = unwrap_clipdev_envelope(text)
    normalized = text.replace("\r\n", "\n")
    lines = normalized.split("\n")
    blocks: list[PatchBlock] = []
    index = 0

    while index < len(lines):
        line = lines[index]
        if line == SEARCH_OPEN:
            number = len(blocks) + 1
            path = _path_line(lines, index, number)
            divider = index + 1
            while divider < len(lines) and lines[divider] != SEARCH_DIVIDER:
                if _looks_like_marker(lines[divider]):
                    raise PatchError(
                        f"Block {number} is truncated or contains a malformed marker "
                        f"before {SEARCH_DIVIDER!r}."
                    )
                divider += 1
            if divider == len(lines):
                raise PatchError(f"Block {number} is missing the {SEARCH_DIVIDER!r} marker.")
            close = divider + 1
            while close < len(lines) and lines[close] != REPLACE_CLOSE:
                if _looks_like_marker(lines[close]):
                    raise PatchError(
                        f"Block {number} is truncated or contains a malformed marker "
                        f"before {REPLACE_CLOSE!r}."
                    )
                close += 1
            if close == len(lines):
                raise PatchError(f"Block {number} is missing the {REPLACE_CLOSE!r} marker.")
            search = "\n".join(lines[index + 1 : divider])
            replacement = "\n".join(lines[divider + 1 : close])
            _validate_elisions(replacement, number, "REPLACE body")
            blocks.append(
                PatchBlock(path, "search", number, search=search, replacement=replacement)
            )
            index = close + 1
            continue

        opening = WHOLE_OPEN.fullmatch(line)
        if opening:
            number = len(blocks) + 1
            path = _path_line(lines, index, number)
            fence = opening.group(1)
            close_fence = index + 1
            while close_fence < len(lines) and lines[close_fence] != fence:
                if lines[close_fence] == SEARCH_OPEN or WHOLE_OPEN.fullmatch(lines[close_fence]):
                    raise PatchError(f"Whole-file block {number} is truncated.")
                close_fence += 1
            if close_fence == len(lines):
                raise PatchError(
                    f"Whole-file block {number} opened with {len(fence)} backticks "
                    "but has no matching closing fence."
                )
            body_lines = lines[index + 1 : close_fence]
            body = "\n".join(body_lines)
            if body_lines:
                body += "\n"
            _validate_elisions(body, number, "whole-file body")
            blocks.append(PatchBlock(path, "whole", number, replacement=body))
            index = close_fence + 1
            continue

        if _looks_like_marker(line):
            raise PatchError(f"Malformed or orphaned patch marker on input line {index + 1}: {line!r}.")
        index += 1

    return PatchDocument(tuple(blocks))


def _comparison_key(path: str) -> str:
    normalized = path.casefold()
    if sys.platform in {"win32", "darwin"}:
        return normalized
    return path


def resolve_target(root: Path, relative: str) -> Path:
    if not isinstance(relative, str) or not relative:
        raise PatchError("Patch path must be a non-empty relative POSIX path.")
    if "\x00" in relative or "\\" in relative:
        raise PatchError(f"Unsafe patch path {relative!r}: use a relative POSIX path.")
    windows_path = PureWindowsPath(relative)
    if relative.startswith("/") or windows_path.is_absolute() or windows_path.drive:
        raise PatchError(f"Absolute paths are not allowed: {relative!r}.")
    if relative.endswith("/"):
        raise PatchError(f"Patch path must name a file, not end in '/': {relative!r}.")
    parts = relative.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise PatchError(f"Unsafe path segment in {relative!r}.")
    reserved = next(
        (part for part in parts if part.casefold() in {".git", ".clipdev"}), None
    )
    if reserved is not None:
        raise PatchError(f"Editing paths under {reserved!r} is not allowed.")

    root = root.resolve(strict=True)
    target = root.joinpath(*parts)
    parent = root
    for component in parts[:-1]:
        parent = parent / component
        if parent.is_symlink() or parent.exists():
            try:
                resolved_parent = parent.resolve(strict=True)
            except OSError as exc:
                raise PatchError(f"Could not resolve parent directory for {relative!r}: {exc}") from exc
            if not resolved_parent.is_relative_to(root):
                raise PatchError(f"Path {relative!r} escapes the repository through a symlink.")
            if not resolved_parent.is_dir():
                raise PatchError(f"Parent of {relative!r} is not a directory.")
    if target.is_symlink():
        raise PatchError(f"Refusing to edit symlink {relative!r}.")
    if target.exists():
        try:
            resolved_target = target.resolve(strict=True)
        except OSError as exc:
            raise PatchError(f"Could not resolve target {relative!r}: {exc}") from exc
        if not resolved_target.is_relative_to(root):
            raise PatchError(f"Path {relative!r} escapes the repository.")
        if not resolved_target.is_file():
            raise PatchError(f"Patch target {relative!r} is not a regular file.")
    return target


def _is_ignored(root: Path, relative: str) -> bool:
    result = subprocess.run(
        ["git", "check-ignore", "--no-index", "--quiet", "--", relative],
        cwd=root,
        capture_output=True,
        check=False,
    )
    if result.returncode == 0:
        return True
    if result.returncode == 1:
        return False
    stderr = result.stderr.decode("utf-8", errors="replace").strip()
    raise GitError(f"Could not check whether {relative!r} is ignored: {stderr}")


def _read_original(path: Path, relative: str) -> tuple[bool, bytes, int | None]:
    if not path.exists():
        return False, b"", None
    try:
        info = path.stat()
        content = path.read_bytes()
    except OSError as exc:
        raise PatchError(f"Could not read {relative!r}: {exc}") from exc
    if b"\x00" in content:
        raise PatchError(f"Refusing to edit binary file {relative!r} (NUL byte found).")
    try:
        content.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PatchError(f"Refusing to edit non-UTF-8 file {relative!r}: {exc}") from exc
    return True, content, stat.S_IMODE(info.st_mode)


def _all_occurrences(text: str, needle: str) -> list[int]:
    found = []
    position = 0
    while True:
        position = text.find(needle, position)
        if position < 0:
            return found
        found.append(position)
        position += 1


def _serialize(text: str, original: bytes, existed: bool) -> bytes:
    line_ending = "\r\n" if existed and b"\r\n" in original else "\n"
    normalized = text.replace("\r\n", "\n")
    if line_ending == "\r\n":
        normalized = normalized.replace("\n", "\r\n")
    return normalized.encode("utf-8")


def _prepare_files(root: Path, document: PatchDocument, allow_shrink: bool) -> list[PreparedFile]:
    grouped: dict[str, list[PatchBlock]] = {}
    display_paths: dict[str, str] = {}
    for block in document.blocks:
        key = _comparison_key(block.path)
        grouped.setdefault(key, []).append(block)
        display_paths.setdefault(key, block.path)

    prepared = []
    for key, blocks in grouped.items():
        relative = display_paths[key]
        block_ids = ", ".join(str(block.number) for block in blocks)
        try:
            target = resolve_target(root, relative)
            if _is_ignored(root, relative):
                raise PatchError(f"Refusing to edit Git-ignored file {relative!r} on Day 1.")
            existed, original_bytes, mode = _read_original(target, relative)
        except (PatchError, GitError) as exc:
            raise PatchError(f"Block(s) {block_ids}, path {relative!r}: {exc}") from exc
        try:
            original_text = original_bytes.decode("utf-8") if existed else ""
        except UnicodeDecodeError as exc:
            raise PatchError(f"Refusing to edit non-UTF-8 file {relative!r}: {exc}") from exc
        normalized_text = original_text.replace("\r\n", "\n")

        whole_blocks = [block for block in blocks if block.kind == "whole"]
        search_blocks = [block for block in blocks if block.kind == "search"]
        if whole_blocks and (len(whole_blocks) != 1 or search_blocks):
            raise PatchError(
                f"Path {relative!r} has duplicate whole-file blocks or mixes whole-file "
                "and SEARCH/REPLACE blocks."
            )

        if whole_blocks:
            block = whole_blocks[0]
            final_text = block.replacement
            if existed and not allow_shrink and len(original_bytes) > 0:
                final_bytes = _serialize(final_text, original_bytes, True)
                if len(final_bytes) < len(original_bytes) * 0.4:
                    raise PatchError(
                        f"Whole-file block {block.number} shrinks {relative!r} by more than "
                        "60%; pass --allow-shrink to confirm."
                    )
            else:
                final_bytes = _serialize(final_text, original_bytes, existed)
            if b"\x00" in final_bytes:
                raise PatchError(
                    f"Patch would create a binary file at {relative!r} (NUL byte found)."
                )
            prepared.append(
                PreparedFile(relative, target, existed, original_bytes, mode, final_bytes)
            )
            continue

        if not existed and len(search_blocks) != 1:
            raise PatchError(
                f"New file {relative!r} must have exactly one empty-SEARCH block."
            )
        if not existed:
            block = search_blocks[0]
            if block.search:
                raise PatchError(
                    f"Block {block.number} requires existing file {relative!r}, but it does not exist."
                )
            final_bytes = _serialize(block.replacement, b"", False)
            if b"\x00" in final_bytes:
                raise PatchError(
                    f"Patch would create a binary file at {relative!r} (NUL byte found)."
                )
            prepared.append(
                PreparedFile(relative, target, False, b"", None, final_bytes)
            )
            continue

        seen_searches: set[str] = set()
        matches: list[tuple[int, int, str, int]] = []
        for block in search_blocks:
            if not block.search:
                raise PatchError(
                    f"Block {block.number} has empty SEARCH for existing file {relative!r}; "
                    "empty SEARCH is reserved for creating new files."
                )
            if block.search in seen_searches:
                raise PatchError(
                    f"Block {block.number} duplicates a SEARCH block for {relative!r}."
                )
            seen_searches.add(block.search)
            occurrences = _all_occurrences(normalized_text, block.search)
            if not occurrences:
                raise PatchError(
                    f"Block {block.number} SEARCH did not match {relative!r} exactly."
                )
            if len(occurrences) != 1:
                raise PatchError(
                    f"Block {block.number} SEARCH matched {relative!r} {len(occurrences)} "
                    "times; exactly one match is required."
                )
            start = occurrences[0]
            matches.append(
                (start, start + len(block.search), block.replacement, block.number)
            )

        matches.sort(key=lambda item: item[0])
        for previous, current in itertools.pairwise(matches):
            if current[0] < previous[1]:
                raise PatchError(
                    f"SEARCH blocks {previous[3]} and {current[3]} overlap in {relative!r}."
                )
        final_text = normalized_text
        for start, end, replacement, _ in reversed(matches):
            final_text = final_text[:start] + replacement + final_text[end:]
        final_bytes = _serialize(final_text, original_bytes, True)
        if b"\x00" in final_bytes:
            raise PatchError(
                f"Patch would create a binary file at {relative!r} (NUL byte found)."
            )
        prepared.append(
            PreparedFile(relative, target, True, original_bytes, mode, final_bytes)
        )
    return prepared


def _ensure_parent(root: Path, path: Path) -> list[Path]:
    missing = []
    parent = path.parent
    while parent != root and not parent.exists():
        missing.append(parent)
        parent = parent.parent
    if not parent.resolve(strict=True).is_relative_to(root):
        raise PatchError(f"Target parent {path.parent} escapes the repository.")
    created = []
    try:
        for directory in reversed(missing):
            directory.mkdir()
            created.append(directory)
        if not path.parent.resolve(strict=True).is_relative_to(root):
            raise PatchError(f"Target parent {path.parent} escapes the repository.")
        return created
    except (OSError, PatchError) as exc:
        cleanup_errors = []
        for directory in reversed(created):
            try:
                directory.rmdir()
            except OSError as cleanup_exc:
                cleanup_errors.append(f"{directory}: {cleanup_exc}")
        if cleanup_errors:
            raise PatchError(
                f"Could not prepare target parent for {path}: {exc}. "
                f"Directory cleanup failed for {'; '.join(cleanup_errors)}."
            ) from exc
        raise


def _actual_after(file: PreparedFile) -> tuple[str | None, int | None]:
    if file.path.is_symlink() or not file.path.exists():
        return None, None
    info = file.path.stat()
    return hashlib.sha256(file.path.read_bytes()).hexdigest(), stat.S_IMODE(info.st_mode)


def _fill_after(manifest: dict[str, object], prepared: list[PreparedFile]) -> None:
    entries = manifest["paths"]
    assert isinstance(entries, list)
    for entry, file in zip(entries, prepared, strict=True):
        after_hash, after_mode = _actual_after(file)
        entry["after_sha256"] = after_hash
        entry["after_mode"] = after_mode


def _rollback(
    attempted: list[PreparedFile], created_directories: list[Path]
) -> list[str]:
    errors = []
    for file in reversed(attempted):
        try:
            if file.existed:
                atomic_write(file.path, file.original_bytes, file.mode)
            else:
                atomic_unlink(file.path)
        except OSError as exc:
            errors.append(f"{file.relative_path}: {exc}")
    for directory in reversed(created_directories):
        try:
            directory.rmdir()
        except OSError as exc:
            errors.append(f"could not remove created directory {directory}: {exc}")
    return errors


def apply_patch(
    text: str,
    *,
    cwd: Path | None = None,
    allow_shrink: bool = False,
    dry_run: bool = False,
) -> ApplyResult:
    document = parse_patch(text)
    if document.ignored:
        return ApplyResult(True, dry_run, None, ())
    root = find_repo_root(cwd)
    prepared = _prepare_files(root, document, allow_shrink)
    if not prepared:
        return ApplyResult(False, dry_run, None, ())
    if dry_run:
        return ApplyResult(False, True, None, tuple(file.relative_path for file in prepared))

    with repository_lock(root):
        originals = []
        for file in prepared:
            current = resolve_target(root, file.relative_path)
            if current != file.path:
                raise PatchError(f"Target path changed during validation: {file.relative_path!r}.")
            if _is_ignored(root, file.relative_path):
                raise PatchError(f"Refusing to edit Git-ignored file {file.relative_path!r} on Day 1.")
            exists_now, bytes_now, mode_now = _read_original(current, file.relative_path)
            if (
                exists_now != file.existed
                or bytes_now != file.original_bytes
                or mode_now != file.mode
            ):
                raise PatchError(
                    f"{file.relative_path!r} changed after validation; no files were written."
                )
            originals.append(
                {
                    "path": file.relative_path,
                    "existed": file.existed,
                    "bytes": file.original_bytes,
                    "mode": file.mode,
                }
            )

        manifest = create_checkpoint(root, originals)
        attempted: list[PreparedFile] = []
        created_directories: list[Path] = []
        try:
            for file in prepared:
                attempted.append(file)
                created_directories.extend(_ensure_parent(root, file.path))
                atomic_write(file.path, file.final_bytes, file.mode)
            _fill_after(manifest, prepared)
            manifest["status"] = "applied"
            save_manifest(root, manifest)
        except (OSError, PatchError, GitError, TypeError, ValueError) as exc:
            rollback_errors = _rollback(attempted, created_directories)
            checkpoint_id = int(manifest["id"])
            if rollback_errors:
                try:
                    _fill_after(manifest, prepared)
                    manifest["status"] = "applied"
                    save_manifest(root, manifest)
                    recovery = f" Checkpoint {checkpoint_id} was retained for recovery."
                except (OSError, GitError, TypeError, ValueError) as metadata_exc:
                    recovery = (
                        f" Checkpoint {checkpoint_id} remains but its recovery manifest "
                        f"could not be saved: {metadata_exc}."
                    )
                raise PatchError(
                    f"Patch write failed: {exc}. Rollback failed for "
                    f"{'; '.join(rollback_errors)}.{recovery}"
                ) from exc
            try:
                remove_checkpoint(root, checkpoint_id)
                cleanup = " The checkpoint was removed."
            except (OSError, GitError, TypeError, ValueError) as cleanup_exc:
                cleanup = f" Checkpoint cleanup failed: {cleanup_exc}."
            raise PatchError(
                f"Patch write failed: {exc}. Rollback restored the original files.{cleanup}"
            ) from exc

    return ApplyResult(
        False, False, int(manifest["id"]), tuple(file.relative_path for file in prepared)
    )