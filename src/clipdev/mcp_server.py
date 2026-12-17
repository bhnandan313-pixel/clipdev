from __future__ import annotations

import asyncio
import difflib
import fnmatch
import hmac
import ipaddress
import os
import secrets
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Literal

from rich.console import Console, Group
from rich.panel import Panel
from rich.syntax import Syntax
from rich.text import Text

from . import checkpoint as checkpoint_ops
from . import edits as edit_ops
from .bundle import EXCLUDED_DIRS, get_exclusion_reason, list_repo_files
from .checkpoint import repository_lock
from .config import ClipdevConfig, load_config
from .errors import ClipdevError
from .verify import resolve_verify_command, run_post_apply_verification

ApprovalMode = Literal["terminal", "tty", "host"]
McpTransport = Literal["stdio", "http"]

_PROTECTED_WRITE_PATTERNS = (
    "pyproject.toml",
    "setup.py",
    "setup.cfg",
    "pytest.ini",
    "tox.ini",
    "uv.lock",
    "conftest.py",
    "**/conftest.py",
    "package.json",
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "bun.lock",
    "bun.lockb",
    "gradlew",
    "gradlew.bat",
    "gradle/**",
    "build.gradle",
    "build.gradle.kts",
    "settings.gradle",
    "settings.gradle.kts",
    "Cargo.toml",
    "build.rs",
    "Makefile",
    "justfile",
    ".github/**",
    ".husky/**",
    ".pre-commit-config.yaml",
)


class McpSecurityPolicy:
    def __init__(
        self,
        repo_root: Path,
        cfg: ClipdevConfig,
        *,
        locked_tests: tuple[str, ...] = (),
        allow_protected: bool = False,
    ) -> None:
        self.repo_root = repo_root.resolve(strict=True)
        self.cfg = cfg
        self.locked_tests = tuple(locked_tests)
        self.allow_protected = allow_protected

    def normalize_path(self, raw_path: str) -> str:
        if not isinstance(raw_path, str) or not raw_path or "\x00" in raw_path:
            raise PermissionError("A non-empty repository-relative path is required.")
        if "\\" in raw_path:
            raise PermissionError("Use a relative POSIX path with '/' separators.")
        windows_path = PureWindowsPath(raw_path)
        if raw_path.startswith("/") or windows_path.is_absolute() or windows_path.drive:
            raise PermissionError("Absolute paths are not allowed.")

        parts: list[str] = []
        for component in raw_path.split("/"):
            if component in {"", "."}:
                continue
            if component == "..":
                if not parts:
                    raise PermissionError("Path traversal outside the repository is not allowed.")
                parts.pop()
            else:
                parts.append(component)

        relative = PurePosixPath(*parts).as_posix() if parts else "."
        candidate = self.repo_root.joinpath(*parts)
        current = self.repo_root
        for component in parts:
            current = current / component
            if current.is_symlink():
                raise PermissionError(f"Symlinks are not allowed: {relative!r}.")
        try:
            candidate.resolve(strict=False).relative_to(self.repo_root)
        except (OSError, ValueError) as exc:
            raise PermissionError("Path escapes the repository root.") from exc

        if relative != ".":
            path_parts = relative.split("/")
            if any(part.casefold() == ".git" for part in path_parts):
                raise PermissionError("Access to .git is permanently blocked.")
            if any(part.casefold() in EXCLUDED_DIRS for part in path_parts):
                raise PermissionError(f"Path is excluded by Clipdev safety rules: {relative}.")
            exclusion = get_exclusion_reason(relative, self.cfg.exclude_globs)
            if exclusion is not None:
                raise PermissionError(f"Path is excluded by Clipdev safety rules: {relative}.")
        return relative

    def check_readable(self, raw_path: str) -> str:
        return self.normalize_path(raw_path)

    def is_locked_test(self, relative_path: str) -> bool:
        candidate = relative_path.casefold()
        for pattern in self.locked_tests:
            normalized = pattern.replace("\\", "/").strip("/")
            if fnmatch.fnmatchcase(candidate, normalized.casefold()):
                return True
        return False

    @staticmethod
    def _is_protected(relative_path: str) -> bool:
        candidate = relative_path.casefold()
        basename = PurePosixPath(candidate).name
        for pattern in _PROTECTED_WRITE_PATTERNS:
            normalized = pattern.casefold()
            if fnmatch.fnmatchcase(candidate, normalized):
                return True
            if "/" not in normalized and fnmatch.fnmatchcase(basename, normalized):
                return True
        return False

    def check_writable(self, raw_path: str) -> bool:
        relative = self.normalize_path(raw_path)
        if relative.casefold() == ".clipdev.toml":
            raise PermissionError(".clipdev.toml is permanently write-blocked.")
        if self.is_locked_test(relative):
            raise PermissionError(f"Locked test path cannot be changed: {relative}.")
        if self._is_protected(relative):
            if not self.allow_protected:
                raise PermissionError(
                    f"Protected build/config path cannot be changed by default: {relative}."
                )
            return True
        return False


class ApprovalGate:
    def __init__(
        self,
        mode: ApprovalMode = "terminal",
        *,
        approval_timeout_s: float = 120.0,
    ) -> None:
        if mode not in {"terminal", "tty", "host"}:
            raise ValueError(f"Unknown approval mode: {mode!r}.")
        if approval_timeout_s <= 0:
            raise ValueError("Approval timeout must be greater than zero.")
        self.mode = mode
        self.approval_timeout_s = approval_timeout_s
        self._lock = asyncio.Lock()

    @staticmethod
    def _panel(reason: str, summary: str, diff: str, require_word: str | None) -> Panel:
        content: list[Any] = [
            Text(f"Reason: {reason or '(not provided)'}"),
            Text(summary),
        ]
        if diff:
            content.append(Syntax(diff, "diff", word_wrap=False))
        else:
            content.append(Text("(no textual diff)"))
        prompt = (
            f"Type {require_word} to approve:"
            if require_word
            else "Type y to approve:"
        )
        content.append(Text(prompt, style="bold yellow"))
        return Panel(Group(*content), title="Clipdev MCP approval", border_style="yellow")

    @staticmethod
    def _read_stdin() -> str:
        return sys.stdin.readline()

    @staticmethod
    def _read_tty(panel: Panel) -> str:
        if os.name == "nt":
            with (
                open("CONIN$", "r", encoding="utf-8", errors="replace") as input_stream,
                open("CONOUT$", "w", encoding="utf-8", errors="replace") as output_stream,
            ):
                Console(file=output_stream).print(panel)
                output_stream.write("\a")
                output_stream.flush()
                return input_stream.readline()
        with open("/dev/tty", "r+", encoding="utf-8", errors="replace") as tty:
            Console(file=tty).print(panel)
            tty.write("\a")
            tty.flush()
            return tty.readline()

    async def confirm(
        self,
        *,
        reason: str,
        summary: str,
        diff: str = "",
        require_word: str | None = None,
    ) -> bool:
        async with self._lock:
            if self.mode == "host":
                print(
                    f"[clipdev-mcp] host approval: {reason or '(no reason)'}; {summary}",
                    file=sys.stderr,
                    flush=True,
                )
                return True

            panel = self._panel(reason, summary, diff, require_word)
            if self.mode == "terminal":
                Console(stderr=True).print(panel)
                print("\a", end="", file=sys.stderr, flush=True)
                reader: Callable[[], str] = self._read_stdin
            else:
                reader = lambda: self._read_tty(panel)

            try:
                response = await asyncio.wait_for(
                    asyncio.to_thread(reader),
                    timeout=self.approval_timeout_s,
                )
            except TimeoutError:
                print("[clipdev-mcp] approval timed out; denied.", file=sys.stderr)
                return False
            except OSError as exc:
                if self.mode == "tty":
                    print(
                        "[clipdev-mcp] No controlling terminal is available; "
                        "pass --approval host for GUI clients or use --transport http.",
                        file=sys.stderr,
                    )
                else:
                    print(f"[clipdev-mcp] Could not read approval: {exc}", file=sys.stderr)
                return False

            if not response:
                print("[clipdev-mcp] approval input ended; denied.", file=sys.stderr)
                return False
            answer = response.strip()
            if require_word is not None:
                return answer == require_word
            return answer.casefold() in {"y", "yes"}


class ClipdevMcpService:
    def __init__(
        self,
        repo_root: Path,
        approval_gate: ApprovalGate,
        *,
        locked_tests: tuple[str, ...] = (),
        allow_protected: bool = False,
    ) -> None:
        self.repo_root = repo_root.resolve(strict=True)
        self.cfg = load_config(self.repo_root)
        self.policy = McpSecurityPolicy(
            self.repo_root,
            self.cfg,
            locked_tests=locked_tests,
            allow_protected=allow_protected,
        )
        self.approval_gate = approval_gate
        self.latest_checkpoint_id: int | None = None

    @staticmethod
    def _error(exc: Exception) -> dict[str, Any]:
        return {"ok": False, "error": str(exc) or type(exc).__name__}

    def _within_scope(self, relative: str, scope: str | None) -> bool:
        return (
            scope is None
            or scope == "."
            or relative == scope
            or relative.startswith(scope + "/")
        )

    async def repo_search_read(
        self,
        mode: Literal["list", "search", "read"],
        path: str | None = None,
        query: str | None = None,
        start_line: int = 1,
        end_line: int | None = None,
        max_results: int = 50,
    ) -> dict[str, Any]:
        try:
            if mode not in {"list", "search", "read"}:
                raise ValueError(f"Unsupported repository operation: {mode!r}.")
            if (
                isinstance(max_results, bool)
                or not isinstance(max_results, int)
                or max_results < 1
            ):
                raise ValueError("max_results must be a positive integer.")
            if mode == "read":
                print("[clipdev-mcp] read request.", file=sys.stderr, flush=True)
            elif mode == "search":
                print("[clipdev-mcp] search request.", file=sys.stderr, flush=True)
            if path is not None:
                scope = self.policy.check_readable(path)
            else:
                scope = None

            if mode == "read":
                if path is None:
                    raise ValueError("path is required for read mode.")
                if (
                    isinstance(start_line, bool)
                    or not isinstance(start_line, int)
                    or start_line < 1
                ):
                    raise ValueError("start_line must be a positive integer.")
                if end_line is not None and (
                    isinstance(end_line, bool)
                    or not isinstance(end_line, int)
                    or end_line < start_line
                ):
                    raise ValueError("end_line must be greater than or equal to start_line.")
                return self._read_file(scope or ".", start_line, end_line)

            if mode == "search" and not query:
                raise ValueError("query is required for search mode.")
            files = sorted(list_repo_files(self.repo_root))
            if mode == "list":
                readable: list[str] = []
                for candidate in files:
                    try:
                        relative = self.policy.check_readable(candidate)
                    except PermissionError:
                        continue
                    if self._within_scope(relative, scope):
                        readable.append(relative)
                return {
                    "ok": True,
                    "paths": readable[:max_results],
                    "truncated": len(readable) > max_results,
                }

            matches: list[dict[str, Any]] = []
            for candidate in files:
                try:
                    relative = self.policy.check_readable(candidate)
                except PermissionError:
                    continue
                if not self._within_scope(relative, scope):
                    continue
                file_path = self.repo_root.joinpath(*relative.split("/"))
                try:
                    if file_path.stat().st_size > self.cfg.max_file_bytes:
                        continue
                    contents = file_path.read_bytes()
                    if b"\x00" in contents:
                        continue
                    text = contents.decode("utf-8")
                except (OSError, UnicodeDecodeError):
                    continue
                for number, line in enumerate(text.splitlines(), start=1):
                    if query in line:
                        matches.append({"path": relative, "line": number, "text": line})
                        if len(matches) > max_results:
                            print(
                                f"[clipdev-mcp] search completed; returned {max_results} result(s).",
                                file=sys.stderr,
                                flush=True,
                            )
                            return {
                                "ok": True,
                                "matches": matches[:max_results],
                                "truncated": True,
                            }
            print(
                f"[clipdev-mcp] search completed; returned {len(matches)} result(s).",
                file=sys.stderr,
                flush=True,
            )
            return {"ok": True, "matches": matches, "truncated": False}
        except (ClipdevError, OSError, RuntimeError, TypeError, ValueError) as exc:
            return self._error(exc)

    def _read_file(
        self,
        relative: str,
        start_line: int,
        end_line: int | None,
    ) -> dict[str, Any]:
        file_path = self.repo_root.joinpath(*relative.split("/"))
        if not file_path.is_file():
            raise ValueError(f"Not a readable file: {relative}.")
        output: list[str] = []
        output_size = 0
        total_lines = 0
        truncated = False
        capturing = True
        with file_path.open("rb") as stream:
            for raw_line in stream:
                if b"\x00" in raw_line:
                    raise ValueError(f"Refusing to read binary file: {relative}.")
                try:
                    line = raw_line.decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise ValueError(f"Refusing to read non-UTF-8 file: {relative}.") from exc
                total_lines += 1
                if total_lines < start_line or (
                    end_line is not None and total_lines > end_line
                ):
                    continue
                if not capturing:
                    truncated = True
                    continue
                encoded = line.encode("utf-8")
                remaining = self.cfg.max_file_bytes - output_size
                if len(encoded) > remaining:
                    output.append(encoded[:remaining].decode("utf-8", errors="ignore"))
                    output_size = self.cfg.max_file_bytes
                    truncated = True
                    capturing = False
                else:
                    output.append(line)
                    output_size += len(encoded)
        actual_end = min(end_line or total_lines, total_lines)
        content = "".join(output)
        print(
            f"[clipdev-mcp] read {relative} lines {start_line}-{actual_end}.",
            file=sys.stderr,
            flush=True,
        )
        return {
            "ok": True,
            "path": relative,
            "start_line": start_line,
            "end_line": actual_end,
            "total_lines": total_lines,
            "truncated": truncated,
            "content": content,
        }

    @staticmethod
    def _preview(prepared: list[edit_ops.PreparedFile]) -> tuple[str, int, int]:
        chunks: list[str] = []
        added = 0
        removed = 0
        for file in prepared:
            before = file.original_bytes.decode("utf-8").splitlines(keepends=True)
            after = file.final_bytes.decode("utf-8").splitlines(keepends=True)
            diff = list(
                difflib.unified_diff(
                    before,
                    after,
                    fromfile=f"a/{file.relative_path}" if file.existed else "/dev/null",
                    tofile=f"b/{file.relative_path}",
                )
            )
            chunks.extend(diff)
            added += sum(line.startswith("+") and not line.startswith("+++") for line in diff)
            removed += sum(line.startswith("-") and not line.startswith("---") for line in diff)
        return "".join(chunks), added, removed

    async def apply_patch(self, patch: str, reason: str = "") -> dict[str, Any]:
        try:
            document = edit_ops.parse_patch(patch)
            if document.ignored:
                return {
                    "ok": True,
                    "checkpoint_id": None,
                    "files": [],
                    "added": 0,
                    "removed": 0,
                    "ignored": True,
                }
            if not document.blocks:
                return {
                    "ok": True,
                    "checkpoint_id": None,
                    "files": [],
                    "added": 0,
                    "removed": 0,
                }

            requires_elevated_confirm = False
            for block in document.blocks:
                requires_elevated_confirm |= self.policy.check_writable(block.path)
            prepared = edit_ops._prepare_files(self.repo_root, document, False)
            diff, added, removed = self._preview(prepared)
            paths = [file.relative_path for file in prepared]
            summary = (
                f"Files: {', '.join(paths)}; "
                f"+{added} added / -{removed} removed."
            )
            approved = await self.approval_gate.confirm(
                reason=reason,
                summary=summary,
                diff=diff,
                require_word="ALLOW" if requires_elevated_confirm else None,
            )
            if not approved:
                return self._error(PermissionError("Patch approval denied."))

            result = edit_ops.apply_patch(patch, cwd=self.repo_root)
            self.latest_checkpoint_id = result.checkpoint_id
            return {
                "ok": True,
                "checkpoint_id": result.checkpoint_id,
                "files": list(result.paths),
                "added": added,
                "removed": removed,
            }
        except (ClipdevError, OSError, RuntimeError, TypeError, ValueError) as exc:
            return self._error(exc)

    async def run_verify(
        self,
        target: Literal["build", "test", "lint"] = "test",
        rollback_on_fail: bool = False,
    ) -> dict[str, Any]:
        try:
            command = resolve_verify_command(self.cfg, target)
            if not command:
                return self._error(
                    ValueError(f"No command configured for verify target {target!r}.")
                )
            summary = (
                f"Run {target}: argv={command!r}; "
                f"rollback_on_fail={rollback_on_fail}."
            )
            if not await self.approval_gate.confirm(
                reason="Run the configured repository verification command.",
                summary=summary,
            ):
                return self._error(PermissionError("Verification approval denied."))

            outcome = run_post_apply_verification(
                self.repo_root,
                self.cfg,
                target=target,
                verify_override=True,
                rollback_on_fail=False,
                console=Console(stderr=True),
            )
            result = outcome.result
            if result is None:
                return self._error(
                    RuntimeError(outcome.skipped_reason or "Verification did not run.")
                )
            rolled_back = False
            rollback_error: str | None = None
            if not outcome.ok and rollback_on_fail and self.latest_checkpoint_id is not None:
                try:
                    with repository_lock(self.repo_root):
                        checkpoint_id, _ = checkpoint_ops.undo_checkpoint(
                            self.repo_root, self.latest_checkpoint_id
                        )
                    self.latest_checkpoint_id = None
                    rolled_back = True
                except (ClipdevError, OSError, RuntimeError, TypeError, ValueError) as exc:
                    rollback_error = str(exc)
                    checkpoint_id = self.latest_checkpoint_id
            output_lines = result.output.splitlines()
            output = "\n".join(output_lines[: self.cfg.max_error_lines])
            payload: dict[str, Any] = {
                "ok": outcome.ok,
                "target": target,
                "command": list(command),
                "exit_code": result.exit_code,
                "duration_s": result.duration_s,
                "rolled_back": rolled_back,
                "output": output,
            }
            if rollback_error is not None:
                payload["rollback_error"] = rollback_error
                payload["rollback_checkpoint_id"] = checkpoint_id
            return payload
        except (ClipdevError, OSError, RuntimeError, TypeError, ValueError) as exc:
            return self._error(exc)

    async def undo(self, checkpoint_id: str | None = None) -> dict[str, Any]:
        try:
            manifests = checkpoint_ops._load_manifests(self.repo_root)
            applied = [item for item in manifests if item.get("status") == "applied"]
            if checkpoint_id is None:
                if not applied:
                    raise ValueError("There are no applied checkpoints to undo.")
                manifest = max(applied, key=lambda item: int(item["id"]))
            else:
                try:
                    numeric_id = int(checkpoint_id)
                except (TypeError, ValueError) as exc:
                    raise ValueError(f"Invalid checkpoint ID: {checkpoint_id!r}.") from exc
                manifest = next(
                    (
                        item
                        for item in applied
                        if int(item["id"]) == numeric_id
                    ),
                    None,
                )
                if manifest is None:
                    raise ValueError(f"Applied checkpoint {numeric_id} does not exist.")
            numeric_id = int(manifest["id"])
            paths = [
                str(entry["path"])
                for entry in manifest["paths"]
                if isinstance(entry, dict) and isinstance(entry.get("path"), str)
            ]
            summary = f"Undo checkpoint {numeric_id}; affected files: {', '.join(paths)}."
            if not await self.approval_gate.confirm(
                reason="Undo an applied Clipdev checkpoint.",
                summary=summary,
            ):
                return self._error(PermissionError("Undo approval denied."))
            with repository_lock(self.repo_root):
                undone_id, undone_paths = checkpoint_ops.undo_checkpoint(
                    self.repo_root, numeric_id
                )
            if self.latest_checkpoint_id == undone_id:
                self.latest_checkpoint_id = None
            return {
                "ok": True,
                "checkpoint_id": undone_id,
                "files": undone_paths,
            }
        except (ClipdevError, OSError, RuntimeError, TypeError, ValueError) as exc:
            return self._error(exc)


class BearerAuthMiddleware:
    def __init__(
        self,
        app: Callable[..., Any],
        token: str,
        *,
        on_activity: Callable[[], None] | None = None,
    ) -> None:
        if not token:
            raise ValueError("Bearer token must not be empty.")
        self.app = app
        self._token = token.encode("utf-8")
        self.on_activity = on_activity

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        headers = scope.get("headers", [])
        auth_values = [value for key, value in headers if key.lower() == b"authorization"]
        valid = False
        if len(auth_values) == 1:
            scheme, separator, supplied = auth_values[0].partition(b" ")
            valid = (
                bool(separator)
                and scheme.lower() == b"bearer"
                and bool(supplied)
                and hmac.compare_digest(supplied, self._token)
            )
        if not valid:
            client = scope.get("client")
            client_ip = client[0] if isinstance(client, (tuple, list)) and client else "unknown"
            print(
                f"[clipdev-mcp] rejected unauthenticated HTTP request from {client_ip}.",
                file=sys.stderr,
                flush=True,
            )
            body = b'{"error":"Unauthorized"}'
            await send(
                {
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode("ascii")),
                        (b"www-authenticate", b'Bearer realm="clipdev-mcp"'),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})
            return

        if self.on_activity is not None:
            self.on_activity()
        await self.app(scope, receive, send)


@dataclass(slots=True)
class McpServerOptions:
    repo_root: Path
    transport: McpTransport = "stdio"
    host: str = "127.0.0.1"
    port: int = 8765
    allowed_hosts: tuple[str, ...] = ()
    allow_remote_bind: bool = False
    approval: ApprovalMode | None = None
    locked_tests: tuple[str, ...] = ()
    allow_protected: bool = False
    idle_timeout: int = 1800
    approval_timeout: int = 120


def _register_mcp_tools(server: Any, service: ClipdevMcpService) -> Any:
    @server.tool()
    async def repo_search_read(
        mode: Literal["list", "search", "read"],
        path: str | None = None,
        query: str | None = None,
        start_line: int = 1,
        end_line: int | None = None,
        max_results: int = 50,
    ) -> dict[str, Any]:
        return await service.repo_search_read(
            mode,
            path=path,
            query=query,
            start_line=start_line,
            end_line=end_line,
            max_results=max_results,
        )

    @server.tool()
    async def apply_patch(patch: str, reason: str = "") -> dict[str, Any]:
        return await service.apply_patch(patch, reason=reason)

    @server.tool()
    async def run_verify(
        target: Literal["build", "test", "lint"] = "test",
        rollback_on_fail: bool = False,
    ) -> dict[str, Any]:
        return await service.run_verify(target, rollback_on_fail=rollback_on_fail)

    @server.tool()
    async def undo(checkpoint_id: str | None = None) -> dict[str, Any]:
        return await service.undo(checkpoint_id)

    return server


def build_mcp_server(service: ClipdevMcpService) -> Any:
    from mcp.server import MCPServer

    return _register_mcp_tools(MCPServer("clipdev"), service)


def _is_loopback_host(host: str) -> bool:
    if host.casefold() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _allowed_hosts(user_hosts: tuple[str, ...]) -> list[str]:
    hosts = [
        "127.0.0.1",
        "127.0.0.1:*",
        "localhost",
        "localhost:*",
        "[::1]",
        "[::1]:*",
    ]
    for host in user_hosts:
        for allowed in (host, f"{host}:*"):
            if allowed not in hosts:
                hosts.append(allowed)
    return hosts


def run_mcp_server(options: McpServerOptions) -> int:
    try:
        from mcp.server import MCPServer
        from mcp.server.transport_security import TransportSecuritySettings
    except ImportError:
        print(
            'MCP support is optional. Install it with: '
            'uv tool install --editable ".[mcp]" --force',
            file=sys.stderr,
        )
        return 1

    if options.transport not in {"stdio", "http"}:
        print(f"Unsupported MCP transport: {options.transport!r}.", file=sys.stderr)
        return 2
    if options.idle_timeout < 0 or options.approval_timeout <= 0:
        print("Timeout values must be non-negative (approval timeout must be positive).", file=sys.stderr)
        return 2
    if options.port < 1 or options.port > 65535:
        print("HTTP port must be between 1 and 65535.", file=sys.stderr)
        return 2
    if (
        options.transport == "http"
        and not options.allow_remote_bind
        and not _is_loopback_host(options.host)
    ):
        print(
            "Refusing non-loopback HTTP bind without --allow-remote-bind.",
            file=sys.stderr,
        )
        return 2

    approval_mode: ApprovalMode = options.approval or (
        "terminal" if options.transport == "http" else "tty"
    )
    try:
        service = ClipdevMcpService(
            options.repo_root,
            ApprovalGate(
                approval_mode,
                approval_timeout_s=float(options.approval_timeout),
            ),
            locked_tests=options.locked_tests,
            allow_protected=options.allow_protected,
        )
        server = _register_mcp_tools(MCPServer("clipdev"), service)
    except (ClipdevError, OSError, RuntimeError, ValueError) as exc:
        print(f"Could not start Clipdev MCP: {exc}", file=sys.stderr)
        return 1

    if options.transport == "stdio":
        server.run(transport="stdio")
        return 0

    try:
        import uvicorn
    except ImportError:
        print(
            'MCP HTTP support requires uvicorn. Install it with: '
            'uv tool install --editable ".[mcp]" --force',
            file=sys.stderr,
        )
        return 1

    token = os.environ.get("CLIPDEV_MCP_TOKEN") or secrets.token_urlsafe(32)
    last_activity = [time.monotonic()]
    middleware = BearerAuthMiddleware(
        server.streamable_http_app(
            stateless_http=True,
            transport_security=TransportSecuritySettings(
                allowed_hosts=_allowed_hosts(options.allowed_hosts)
            ),
            host=options.host,
        ),
        token,
        on_activity=lambda: last_activity.__setitem__(0, time.monotonic()),
    )
    display_host = f"[{options.host}]" if ":" in options.host and not options.host.startswith("[") else options.host
    print(
        f"Clipdev MCP HTTP endpoint: http://{display_host}:{options.port}/mcp\n"
        f"Bearer token: {token}",
        file=sys.stderr,
        flush=True,
    )

    async def serve() -> None:
        uvicorn_server = uvicorn.Server(
            uvicorn.Config(
                middleware,
                host=options.host,
                port=options.port,
                access_log=False,
            )
        )
        server_task = asyncio.create_task(uvicorn_server.serve())
        watchdog_task: asyncio.Task[None] | None = None
        if options.idle_timeout:
            async def watchdog() -> None:
                while not uvicorn_server.should_exit:
                    await asyncio.sleep(min(1.0, float(options.idle_timeout)))
                    if time.monotonic() - last_activity[0] >= options.idle_timeout:
                        print(
                            "[clipdev-mcp] idle timeout reached; stopping HTTP server.",
                            file=sys.stderr,
                            flush=True,
                        )
                        uvicorn_server.should_exit = True

            watchdog_task = asyncio.create_task(watchdog())
        try:
            await server_task
        finally:
            if watchdog_task is not None:
                watchdog_task.cancel()
                await asyncio.gather(watchdog_task, return_exceptions=True)

    try:
        asyncio.run(serve())
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"Clipdev MCP HTTP server failed: {exc}", file=sys.stderr)
        return 1
    return 0
