from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote

from ..runner import strip_ansi


@dataclass(frozen=True, slots=True)
class FileRef:
    path: str
    line: int | None = None


@dataclass(slots=True)
class ParsedError:
    kind: str
    excerpt: str
    refs: list[FileRef]


_PY_TRACE_RE = re.compile(r'File "([^"]+)", line (\d+)')
_PYTEST_NODE_RE = re.compile(r"^(?:FAILED|ERROR)\s+([^\s:]+)(?:::[^\s]+)?")
_TSC_RE = re.compile(
    r"^\s*((?:[A-Za-z]:[\\/])?[^(\s]+)\((\d+),(\d+)\):\s*(?:error|warning)\s+TS\d+:"
)
_GRADLE_URI_RE = re.compile(
    r"^\s*[ew]:\s+(file://[^\r\n]+?):(\d+)(?::(\d+))?:?\s"
)
_GRADLE_PLAIN_RE = re.compile(
    r"^\s*[ew]:\s+((?:[A-Za-z]:[\\/])?[^:\s]+?\.(?:kt|kts|java)):(\d+)(?::(\d+))?:?"
)
_GENERIC_LOC_RE = re.compile(
    r"^\s*((?:[A-Za-z]:[\\/])?[^:\s]+?\.[A-Za-z0-9]+):(\d+)(?::(\d+))?(?:\s|:)"
)
_SIGNAL_RE = re.compile(
    r"(?:Traceback \(most recent call last\)|^FAILED\s|^ERROR\s|^E\s{3}|"
    r"AssertionError|SyntaxError|TypeError|ValueError|NameError|ImportError|"
    r"ModuleNotFoundError|error TS\d+:|FAILURE:\s*Build failed|^[ew]:\s|"
    r"\berror\b|\bfailed\b|\bexception\b|cannot find|panic:|undefined:)",
    re.IGNORECASE,
)


def _to_repo_rel_posix(raw_path: str, repo_root: Path) -> str | None:
    cleaned = raw_path.strip().strip("'\"")
    if not cleaned or "\x00" in cleaned:
        return None
    if cleaned.startswith("file://"):
        cleaned = cleaned[len("file://") :]
        if cleaned.startswith("localhost/"):
            cleaned = cleaned[len("localhost") :]
        cleaned = unquote(cleaned)
        if re.match(r"^/[A-Za-z]:/", cleaned):
            cleaned = cleaned[1:]

    root_real = repo_root.resolve()
    candidate = Path(cleaned)
    try:
        resolved = (
            candidate.resolve()
            if candidate.is_absolute()
            else (root_real / candidate).resolve()
        )
        rel = resolved.relative_to(root_real)
    except (OSError, ValueError):
        return None

    if not resolved.is_file():
        return None
    return rel.as_posix()


def _detect_kind(text: str, project_type: str | None) -> str:
    if (
        "Traceback (most recent call last):" in text
        or "AssertionError" in text
        or re.search(r"^(?:FAILED|ERROR)\s", text, re.MULTILINE)
        or project_type == "python"
    ):
        return "pytest"
    if (
        re.search(r"error TS\d+:", text)
        or "npm ERR!" in text
        or "ESLint" in text
        or project_type == "node"
    ):
        return "node"
    if (
        "FAILURE: Build failed" in text
        or re.search(r"^[ew]:\s", text, re.MULTILINE)
        or "> Task :" in text
        or project_type == "gradle"
    ):
        return "gradle"
    return "generic"


def parse_error_output(
    raw_output: str,
    repo_root: Path,
    *,
    project_type: str | None = None,
    max_error_lines: int = 120,
) -> ParsedError:
    text = strip_ansi(raw_output).replace("\r\n", "\n").replace("\r", "\n")
    lines = text.splitlines()
    kind = _detect_kind(text, project_type)

    refs: list[FileRef] = []
    seen_refs: set[FileRef] = set()
    signal_indices: set[int] = set()

    def add_ref(raw_path: str, line_no: str | None, idx: int) -> None:
        rel = _to_repo_rel_posix(raw_path, repo_root)
        if rel is None:
            return
        parsed_line = int(line_no) if line_no and line_no.isdigit() else None
        ref = FileRef(path=rel, line=parsed_line)
        if ref not in seen_refs:
            seen_refs.add(ref)
            refs.append(ref)
        signal_indices.add(idx)

    for idx, line in enumerate(lines):
        if m := _PY_TRACE_RE.search(line):
            add_ref(m.group(1), m.group(2), idx)
        if m := _PYTEST_NODE_RE.match(line):
            add_ref(m.group(1), None, idx)
        if m := _TSC_RE.match(line):
            add_ref(m.group(1), m.group(2), idx)
        if (
            (m := _GRADLE_URI_RE.match(line))
            or (m := _GRADLE_PLAIN_RE.match(line))
            or (m := _GENERIC_LOC_RE.match(line))
        ):
            add_ref(m.group(1), m.group(2), idx)

        if _SIGNAL_RE.search(line):
            signal_indices.add(idx)

    selected_indices: set[int] = set()
    for idx in signal_indices:
        selected_indices.add(idx)
        if idx + 1 < len(lines) and lines[idx + 1].strip():
            selected_indices.add(idx + 1)

    if selected_indices:
        candidates = [
            lines[i].rstrip() for i in sorted(selected_indices) if lines[i].strip()
        ]
    else:
        candidates = [ln.rstrip() for ln in lines if ln.strip()]

    deduped: list[str] = []
    seen_lines: set[str] = set()
    for line in candidates:
        if line not in seen_lines:
            seen_lines.add(line)
            deduped.append(line)

    if len(deduped) > max_error_lines:
        deduped = deduped[-max_error_lines:]

    return ParsedError(kind=kind, excerpt="\n".join(deduped), refs=refs)
