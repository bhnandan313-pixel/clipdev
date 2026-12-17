import asyncio
import builtins
import json
import subprocess
import sys

import pytest

from clipdev.checkpoint import list_checkpoints
from clipdev.cli import main
from clipdev.config import ClipdevConfig
from clipdev.mcp_server import (
    ApprovalGate,
    BearerAuthMiddleware,
    ClipdevMcpService,
    McpSecurityPolicy,
    build_mcp_server,
)


def init_repo(path):
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(
        ["git", "-C", str(path), "config", "user.name", "Test User"], check=True
    )
    subprocess.run(
        ["git", "-C", str(path), "config", "user.email", "test@example.com"],
        check=True,
    )
    (path / "target.txt").write_text("before\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "add", "-A"], check=True)
    subprocess.run(
        ["git", "-C", str(path), "commit", "-qm", "initial"], check=True
    )


def search_block(path, search, replacement):
    return (
        f"{path}\n<<<<<<< SEARCH\n{search}\n=======\n{replacement}\n"
        ">>>>>>> REPLACE\n"
    )


class FakeApprovalGate:
    def __init__(self, approved=True, callback=None):
        self.approved = approved
        self.callback = callback
        self.calls = []

    async def confirm(self, **kwargs):
        self.calls.append(kwargs)
        if self.callback is not None:
            self.callback()
        return self.approved


def call_async(coro):
    return asyncio.run(coro)


def test_security_policy_blocks_secrets_traversal_and_excluded_directories(tmp_path):
    policy = McpSecurityPolicy(tmp_path, ClipdevConfig())
    for path in (
        ".env",
        "local.properties",
        "node_modules/pkg/index.js",
        "../outside.txt",
        ".git/config",
    ):
        with pytest.raises(PermissionError):
            policy.check_readable(path)
    assert policy.check_readable(".clipdev.toml") == ".clipdev.toml"
    with pytest.raises(PermissionError, match="permanently write-blocked"):
        policy.check_writable(".clipdev.toml")


def test_security_policy_rejects_symlink_components(tmp_path):
    target = tmp_path / "target.txt"
    target.write_text("safe\n", encoding="utf-8")
    link = tmp_path / "linked.txt"
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("Symlink creation is not available on this system.")
    policy = McpSecurityPolicy(tmp_path, ClipdevConfig())
    with pytest.raises(PermissionError, match="Symlinks"):
        policy.check_readable("linked.txt")


@pytest.mark.parametrize(
    "path",
    (
        "pyproject.toml",
        "package.json",
        "gradlew.bat",
        "conftest.py",
        ".github/workflows/ci.yml",
    ),
)
def test_security_policy_protects_build_and_config_files_by_default(tmp_path, path):
    policy = McpSecurityPolicy(tmp_path, ClipdevConfig())
    with pytest.raises(PermissionError, match="Protected"):
        policy.check_writable(path)


def test_security_policy_can_elevate_protected_but_not_permanent_blocks(tmp_path):
    policy = McpSecurityPolicy(tmp_path, ClipdevConfig(), allow_protected=True)
    assert policy.check_writable("pyproject.toml") is True
    with pytest.raises(PermissionError):
        policy.check_writable(".clipdev.toml")
    with pytest.raises(PermissionError):
        policy.check_writable(".env")


def test_security_policy_locks_tests_for_writes_but_allows_reads(tmp_path):
    policy = McpSecurityPolicy(
        tmp_path, ClipdevConfig(), locked_tests=("tests/test_*.py",)
    )
    assert policy.check_readable("tests/test_unit.py") == "tests/test_unit.py"
    with pytest.raises(PermissionError, match="Locked test"):
        policy.check_writable("tests/test_unit.py")


def test_host_approval_mode_audits_and_approves(capsys):
    gate = ApprovalGate("host")
    approved = call_async(
        gate.confirm(reason="test", summary="Run configured test command.")
    )

    assert approved is True
    assert "host approval" in capsys.readouterr().err


def test_repo_search_read_lists_searches_and_slices_readable_files(tmp_path, capsys):
    init_repo(tmp_path)
    (tmp_path / "notes.txt").write_text("alpha\nbeta\nalpha\n", encoding="utf-8")
    (tmp_path / ".env").write_text("SECRET=hidden\n", encoding="utf-8")
    service = ClipdevMcpService(tmp_path, FakeApprovalGate())

    listed = call_async(service.repo_search_read("list"))
    searched = call_async(service.repo_search_read("search", query="alpha"))
    read = call_async(
        service.repo_search_read("read", path="notes.txt", start_line=2, end_line=2)
    )
    secret = call_async(service.repo_search_read("read", path=".env"))

    assert listed["ok"] is True
    assert "notes.txt" in listed["paths"]
    assert ".env" not in listed["paths"]
    assert searched["matches"] == [
        {"path": "notes.txt", "line": 1, "text": "alpha"},
        {"path": "notes.txt", "line": 3, "text": "alpha"},
    ]
    assert read["content"].replace("\r\n", "\n") == "beta\n"
    assert (read["start_line"], read["end_line"], read["total_lines"]) == (2, 2, 3)
    assert secret["ok"] is False
    assert "[clipdev-mcp] read request." in capsys.readouterr().err


def test_denied_patch_has_no_file_write_or_checkpoint(tmp_path):
    init_repo(tmp_path)
    gate = FakeApprovalGate(approved=False)
    service = ClipdevMcpService(tmp_path, gate)

    result = call_async(service.apply_patch(search_block("target.txt", "before", "after")))

    assert result["ok"] is False
    assert (tmp_path / "target.txt").read_text(encoding="utf-8") == "before\n"
    assert list_checkpoints(tmp_path) == []
    assert len(gate.calls) == 1


def test_approved_patch_is_previewed_checkpointed_and_applied(tmp_path):
    init_repo(tmp_path)
    gate = FakeApprovalGate(
        callback=lambda: (
            None
            if (tmp_path / "target.txt").read_text(encoding="utf-8") == "before\n"
            and list_checkpoints(tmp_path) == []
            else pytest.fail("Patch changed before approval.")
        )
    )
    service = ClipdevMcpService(tmp_path, gate)

    result = call_async(service.apply_patch(search_block("target.txt", "before", "after")))

    assert result == {
        "ok": True,
        "checkpoint_id": 1,
        "files": ["target.txt"],
        "added": 1,
        "removed": 1,
    }
    assert (tmp_path / "target.txt").read_text(encoding="utf-8") == "after\n"
    assert "target.txt" in gate.calls[0]["summary"]
    assert "-before" in gate.calls[0]["diff"]
    assert "+after" in gate.calls[0]["diff"]


def test_allowed_protected_patch_requires_elevated_allow_word(tmp_path):
    init_repo(tmp_path)
    (tmp_path / "pyproject.toml").write_text("before\n", encoding="utf-8")
    gate = FakeApprovalGate()
    service = ClipdevMcpService(tmp_path, gate, allow_protected=True)

    result = call_async(
        service.apply_patch(search_block("pyproject.toml", "before", "after"))
    )

    assert result["ok"] is True
    assert gate.calls[0]["require_word"] == "ALLOW"
    assert (tmp_path / "pyproject.toml").read_text(encoding="utf-8") == "after\n"


def test_patch_of_locked_test_fails_before_approval(tmp_path):
    init_repo(tmp_path)
    test_file = tmp_path / "tests" / "test_unit.py"
    test_file.parent.mkdir()
    test_file.write_text("before\n", encoding="utf-8")
    gate = FakeApprovalGate()
    service = ClipdevMcpService(
        tmp_path, gate, locked_tests=("tests/test_*.py",)
    )

    result = call_async(
        service.apply_patch(search_block("tests/test_unit.py", "before", "after"))
    )

    assert result["ok"] is False
    assert "Locked test" in result["error"]
    assert gate.calls == []


def test_run_verify_requires_config_and_uses_frozen_test_command(tmp_path):
    init_repo(tmp_path)
    gate = FakeApprovalGate()
    unconfigured = ClipdevMcpService(tmp_path, gate)
    refused = call_async(unconfigured.run_verify())
    assert refused["ok"] is False
    assert "No command configured" in refused["error"]
    assert gate.calls == []

    command = [sys.executable, "-c", "print('verified')"]
    (tmp_path / ".clipdev.toml").write_text(
        "test_cmd = ["
        + ", ".join(json.dumps(part) for part in command)
        + "]\n",
        encoding="utf-8",
    )
    service = ClipdevMcpService(tmp_path, gate)
    (tmp_path / ".clipdev.toml").write_text(
        "test_cmd = [\"not-the-startup-command\"]\n", encoding="utf-8"
    )
    verified = call_async(service.run_verify())

    assert verified["ok"] is True
    assert verified["command"] == command
    assert verified["exit_code"] == 0
    assert "verified" in verified["output"]


def test_run_verify_rolls_back_latest_mcp_checkpoint_on_failure(tmp_path):
    init_repo(tmp_path)
    command = [sys.executable, "-c", "raise SystemExit(1)"]
    (tmp_path / ".clipdev.toml").write_text(
        "test_cmd = ["
        + ", ".join(json.dumps(part) for part in command)
        + "]\n",
        encoding="utf-8",
    )
    service = ClipdevMcpService(tmp_path, FakeApprovalGate())
    patched = call_async(
        service.apply_patch(search_block("target.txt", "before", "after"))
    )
    assert patched["ok"] is True

    result = call_async(service.run_verify(rollback_on_fail=True))

    assert result["ok"] is False
    assert result["rolled_back"] is True
    assert (tmp_path / "target.txt").read_text(encoding="utf-8") == "before\n"


def test_undo_preserves_unrelated_uncommitted_files(tmp_path):
    init_repo(tmp_path)
    service = ClipdevMcpService(tmp_path, FakeApprovalGate())
    patched = call_async(
        service.apply_patch(search_block("target.txt", "before", "after"))
    )
    (tmp_path / "unrelated.txt").write_text("keep me\n", encoding="utf-8")

    result = call_async(service.undo())

    assert result == {
        "ok": True,
        "checkpoint_id": patched["checkpoint_id"],
        "files": ["target.txt"],
    }
    assert (tmp_path / "target.txt").read_text(encoding="utf-8") == "before\n"
    assert (tmp_path / "unrelated.txt").read_text(encoding="utf-8") == "keep me\n"


async def asgi_request_async(app, headers=(), scope_type="http"):
    messages = []
    scope = {
        "type": scope_type,
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/mcp",
        "raw_path": b"/mcp",
        "query_string": b"",
        "headers": list(headers),
        "server": ("127.0.0.1", 8765),
        "client": ("127.0.0.1", 45678),
    }

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        messages.append(message)

    await app(scope, receive, send)
    return messages


def asgi_request(app, headers=(), scope_type="http"):
    return call_async(asgi_request_async(app, headers, scope_type))


@pytest.mark.parametrize(
    "headers",
    (
        (),
        ((b"authorization", b"Bearer wrong"),),
        ((b"authorization", b"Basic secret"),),
    ),
)
def test_bearer_auth_rejects_missing_or_invalid_headers(headers):
    called = []

    async def app(scope, receive, send):
        called.append(True)

    middleware = BearerAuthMiddleware(app, "secret")
    messages = asgi_request(middleware, headers)

    assert messages[0]["status"] == 401
    assert (b"www-authenticate", b'Bearer realm="clipdev-mcp"') in messages[0][
        "headers"
    ]
    assert called == []


def test_bearer_auth_passes_valid_header_and_records_activity():
    called = []
    activity = []

    async def app(scope, receive, send):
        called.append(scope["type"])

    middleware = BearerAuthMiddleware(
        app, "secret", on_activity=lambda: activity.append(True)
    )
    asgi_request(middleware, ((b"authorization", b"Bearer secret"),))

    assert called == ["http"]
    assert activity == [True]


def test_bearer_auth_forwards_lifespan_scope_untouched():
    called = []

    async def app(scope, receive, send):
        called.append(scope["type"])

    middleware = BearerAuthMiddleware(app, "secret")
    asgi_request(middleware, scope_type="lifespan")

    assert called == ["lifespan"]


def test_cli_mcp_reports_optional_install_hint_when_dependency_is_missing(
    tmp_path, monkeypatch, capsys
):
    init_repo(tmp_path)
    monkeypatch.chdir(tmp_path)
    original_import = builtins.__import__

    def import_without_mcp(name, *args, **kwargs):
        if name == "mcp.server" or name.startswith("mcp.server."):
            raise ImportError("MCP intentionally unavailable in this test.")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", import_without_mcp)
    result = main(["mcp"])

    assert result != 0
    assert 'uv tool install --editable ".[mcp]" --force' in capsys.readouterr().err


def test_optional_mcp_server_registers_all_tools_and_checks_http_hosts(tmp_path):
    pytest.importorskip("mcp")
    from mcp.server.transport_security import TransportSecuritySettings

    init_repo(tmp_path)
    service = ClipdevMcpService(tmp_path, FakeApprovalGate())
    server = build_mcp_server(service)
    names = {tool.name for tool in server._tool_manager.list_tools()}
    assert names == {"repo_search_read", "apply_patch", "run_verify", "undo"}

    mcp_app = server.streamable_http_app(
        stateless_http=True,
        transport_security=TransportSecuritySettings(
            allowed_hosts=["127.0.0.1", "127.0.0.1:*"]
        ),
    )
    middleware = BearerAuthMiddleware(mcp_app, "secret")

    async def requests_with_lifespan():
        async with mcp_app.router.lifespan_context(mcp_app):
            unauthorized = await asgi_request_async(
                middleware, ((b"host", b"evil.test"),)
            )
            denied_host = await asgi_request_async(
                middleware,
                (
                    (b"host", b"evil.test"),
                    (b"authorization", b"Bearer secret"),
                ),
            )
            allowed_host = await asgi_request_async(
                middleware,
                (
                    (b"host", b"127.0.0.1:8765"),
                    (b"authorization", b"Bearer secret"),
                ),
            )
            return unauthorized, denied_host, allowed_host

    unauthorized, denied_host, allowed_host = call_async(
        requests_with_lifespan()
    )
    assert unauthorized[0]["status"] == 401
    assert denied_host[0]["status"] == 421
    assert allowed_host[0]["status"] not in {401, 421}
