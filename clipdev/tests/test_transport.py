import hashlib
import io
import subprocess

import pyperclip
import pytest
from rich.console import Console

from clipdev import cli
from clipdev.transport import (
    MemoryTransport,
    PyperclipTransport,
    TrackedClipboardTransport,
    TransportUnavailableError,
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
    subprocess.run(["git", "-C", str(path), "add", "target.txt"], check=True)
    subprocess.run(
        ["git", "-C", str(path), "commit", "-qm", "initial"], check=True
    )


def patch():
    return (
        "target.txt\n<<<<<<< SEARCH\nbefore\n=======\nafter\n"
        ">>>>>>> REPLACE\n"
    )


def stopping_sleep(_interval):
    raise KeyboardInterrupt


def test_pyperclip_failures_are_actionable(monkeypatch):
    def fail():
        raise pyperclip.PyperclipException("backend missing")

    monkeypatch.setattr(pyperclip, "paste", fail)
    with pytest.raises(TransportUnavailableError, match="system clipboard backend"):
        PyperclipTransport().read()


def test_watch_seeds_startup_clipboard_without_applying(tmp_path):
    init_repo(tmp_path)
    transport = MemoryTransport(patch())
    with pytest.raises(KeyboardInterrupt):
        cli._watch(
            transport,
            cwd=tmp_path,
            console=Console(file=io.StringIO(), force_terminal=False),
            sleep_fn=stopping_sleep,
        )

    assert (tmp_path / "target.txt").read_text(encoding="utf-8") == "before\n"


def test_watch_ignores_its_own_clipboard_write(tmp_path):
    init_repo(tmp_path)
    memory = MemoryTransport("ordinary text")
    tracked = TrackedClipboardTransport(memory)
    sleeps = 0

    def write_then_stop(_interval):
        nonlocal sleeps
        sleeps += 1
        if sleeps == 1:
            tracked.write(patch())
        else:
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        cli._watch(
            tracked,
            cwd=tmp_path,
            console=Console(file=io.StringIO(), force_terminal=False),
            sleep_fn=write_then_stop,
        )

    assert hashlib.sha256(patch().encode()).hexdigest() in tracked.written_hashes
    assert (tmp_path / "target.txt").read_text(encoding="utf-8") == "before\n"


def test_watch_ignores_prompt_sentinel_and_non_patch_text(tmp_path):
    init_repo(tmp_path)
    transport = MemoryTransport("ordinary text")
    values = [
        "ordinary changed text",
        "<!-- clipdev:prompt -->\n" + patch(),
    ]
    sleeps = 0

    def update_clipboard(_interval):
        nonlocal sleeps
        if sleeps == len(values):
            raise KeyboardInterrupt
        transport.text = values[sleeps]
        sleeps += 1

    with pytest.raises(KeyboardInterrupt):
        cli._watch(
            transport,
            cwd=tmp_path,
            console=Console(file=io.StringIO(), force_terminal=False),
            sleep_fn=update_clipboard,
        )

    assert (tmp_path / "target.txt").read_text(encoding="utf-8") == "before\n"


def test_watch_survives_parse_failure_and_applies_next_patch(tmp_path):
    init_repo(tmp_path)
    transport = MemoryTransport("ordinary text")
    values = [
        "broken.txt\n<<<<<<< SEARCH\nold\n=======\nnew\n",
        patch(),
    ]
    sleeps = 0
    output = io.StringIO()

    def update_clipboard(_interval):
        nonlocal sleeps
        if sleeps == len(values):
            raise KeyboardInterrupt
        transport.text = values[sleeps]
        sleeps += 1

    with pytest.raises(KeyboardInterrupt):
        cli._watch(
            transport,
            cwd=tmp_path,
            console=Console(file=output, force_terminal=False),
            sleep_fn=update_clipboard,
        )

    assert "Patch rejected" in output.getvalue()
    assert (tmp_path / "target.txt").read_text(encoding="utf-8") == "after\n"
