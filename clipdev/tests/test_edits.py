import subprocess

import pytest

from clipdev import edits
from clipdev.errors import PatchError


def init_repo(path):
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(
        ["git", "-C", str(path), "config", "user.name", "Test User"], check=True
    )
    subprocess.run(
        ["git", "-C", str(path), "config", "user.email", "test@example.com"],
        check=True,
    )
    (path / "tracked.txt").write_text("tracked\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "add", "tracked.txt"], check=True)
    subprocess.run(
        ["git", "-C", str(path), "commit", "-qm", "initial"], check=True
    )


def search_block(path, search, replacement):
    return (
        f"{path}\n<<<<<<< SEARCH\n{search}\n=======\n{replacement}\n"
        ">>>>>>> REPLACE\n"
    )


def test_applies_multifile_search_and_nested_markdown_fence(tmp_path):
    init_repo(tmp_path)
    (tmp_path / "app.py").write_text("value = 1\n", encoding="utf-8")
    (tmp_path / "guide.md").write_text(
        "# Old\n\n```python\nprint(1)\n```\n", encoding="utf-8"
    )
    payload = (
        search_block("app.py", "value = 1", "value = 2")
        + "\n"
        + "guide.md\n````whole\n# New\n\n```python\nprint(2)\n```\n````\n"
    )

    result = edits.apply_patch(payload, cwd=tmp_path)

    assert result.paths == ("app.py", "guide.md")
    assert result.checkpoint_id == 1
    assert (tmp_path / "app.py").read_text(encoding="utf-8") == "value = 2\n"
    assert (tmp_path / "guide.md").read_text(encoding="utf-8") == (
        "# New\n\n```python\nprint(2)\n```\n"
    )


def test_empty_search_creates_but_refuses_existing_file(tmp_path):
    init_repo(tmp_path)
    create = search_block("new.txt", "", "created")
    edits.apply_patch(create, cwd=tmp_path)
    assert (tmp_path / "new.txt").read_text(encoding="utf-8") == "created"

    with pytest.raises(PatchError, match="empty SEARCH"):
        edits.apply_patch(search_block("tracked.txt", "", "collision"), cwd=tmp_path)


@pytest.mark.parametrize(
    "payload",
    [
        "file.py\n<<<<<<< SEARCH\nold\n=======\nnew\n",
        "file.py\n<<<<<<< SEARCH\nold\n=======\nnew\n>>>>>>> REPLACE extra\n",
        "=======\norphan\n",
        "file.py\n```whole\nbody\n````\n",
        "<<<<<<< SEARCH\nold\n=======\nnew\n>>>>>>> REPLACE\n",
    ],
)
def test_rejects_truncated_or_malformed_blocks(tmp_path, payload):
    init_repo(tmp_path)
    with pytest.raises(PatchError):
        edits.apply_patch(payload, cwd=tmp_path)
    assert not (tmp_path / "file.py").exists()


@pytest.mark.parametrize(
    "blocks, message",
    [
        (
            search_block("tracked.txt", "tracked", "first")
            + search_block("tracked.txt", "tracked", "second"),
            "duplicates",
        ),
        (
            search_block("tracked.txt", "track", "first")
            + search_block("tracked.txt", "acked", "second"),
            "overlap",
        ),
    ],
)
def test_rejects_duplicate_and_overlapping_edits(tmp_path, blocks, message):
    init_repo(tmp_path)
    with pytest.raises(PatchError, match=message):
        edits.apply_patch(blocks, cwd=tmp_path)
    assert (tmp_path / "tracked.txt").read_text(encoding="utf-8") == "tracked\n"


def test_applies_nonoverlapping_searches_to_same_file(tmp_path):
    init_repo(tmp_path)
    target = tmp_path / "tracked.txt"
    target.write_text("first middle last\n", encoding="utf-8")
    payload = search_block("tracked.txt", "first", "FIRST") + search_block(
        "tracked.txt", "last", "LAST"
    )

    edits.apply_patch(payload, cwd=tmp_path)

    assert target.read_text(encoding="utf-8") == "FIRST middle LAST\n"


@pytest.mark.parametrize(
    "blocks",
    [
        "tracked.txt\n```whole\none\n```\ntracked.txt\n```whole\ntwo\n```\n",
        "tracked.txt\n```whole\none\n```\n"
        + search_block("tracked.txt", "tracked", "changed"),
    ],
)
def test_rejects_duplicate_whole_and_mixed_blocks(tmp_path, blocks):
    init_repo(tmp_path)
    with pytest.raises(PatchError, match="duplicate whole-file|mixes whole-file"):
        edits.apply_patch(blocks, cwd=tmp_path, allow_shrink=True)
    assert (tmp_path / "tracked.txt").read_text(encoding="utf-8") == "tracked\n"


def test_casefolded_paths_collide_on_windows_and_macos(tmp_path, monkeypatch):
    init_repo(tmp_path)
    monkeypatch.setattr(edits.sys, "platform", "win32")
    payload = (
        "tracked.txt\n```whole\nfirst\n```\n"
        "TRACKED.TXT\n```whole\nsecond\n```\n"
    )
    with pytest.raises(PatchError, match="duplicate whole-file"):
        edits.apply_patch(payload, cwd=tmp_path, allow_shrink=True)


def test_rejects_ambiguous_search(tmp_path):
    init_repo(tmp_path)
    (tmp_path / "tracked.txt").write_text("x = 1\nx = 1\n", encoding="utf-8")
    with pytest.raises(PatchError, match="matched.*2 times"):
        edits.apply_patch(search_block("tracked.txt", "x = 1", "x = 2"), cwd=tmp_path)
    assert (tmp_path / "tracked.txt").read_text(encoding="utf-8") == "x = 1\nx = 1\n"


@pytest.mark.parametrize(
    "payload",
    [
        search_block("tracked.txt", "tracked", "// ... existing code ..."),
        "tracked.txt\n```whole\n...\n```\n",
    ],
)
def test_rejects_elisions(tmp_path, payload):
    init_repo(tmp_path)
    with pytest.raises(PatchError, match="elision"):
        edits.apply_patch(payload, cwd=tmp_path)


def test_whole_file_shrink_guard_and_override(tmp_path):
    init_repo(tmp_path)
    original = "line one\nline two\nline three\nline four\n"
    (tmp_path / "tracked.txt").write_text(original, encoding="utf-8")
    payload = "tracked.txt\n```whole\nshort\n```\n"
    with pytest.raises(PatchError, match="more than 60%"):
        edits.apply_patch(payload, cwd=tmp_path)
    assert (tmp_path / "tracked.txt").read_text(encoding="utf-8") == original

    edits.apply_patch(payload, cwd=tmp_path, allow_shrink=True)
    assert (tmp_path / "tracked.txt").read_text(encoding="utf-8") == "short\n"


def test_preserves_crlf_line_endings(tmp_path):
    init_repo(tmp_path)
    target = tmp_path / "tracked.txt"
    target.write_bytes(b"first\r\nsecond\r\n")
    edits.apply_patch(
        search_block("tracked.txt", "first\nsecond", "FIRST\nSECOND"), cwd=tmp_path
    )
    assert target.read_bytes() == b"FIRST\r\nSECOND\r\n"


@pytest.mark.parametrize(
    "relative",
    [
        "../outside.txt",
        "/absolute.txt",
        "C:/absolute.txt",
        "folder\\file.txt",
        ".git/config",
        "folder/.git/config",
        ".clipdev/state",
        "folder/",
    ],
)
def test_rejects_unsafe_paths(tmp_path, relative):
    init_repo(tmp_path)
    with pytest.raises(PatchError):
        edits.apply_patch(search_block(relative, "", "content"), cwd=tmp_path)


def test_rejects_symlink_parent_escape(tmp_path):
    init_repo(tmp_path)
    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    outside.mkdir()
    link = tmp_path / "escape"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"Symlink creation is unavailable: {exc}")

    with pytest.raises(PatchError, match="escapes the repository"):
        edits.apply_patch(search_block("escape/file.txt", "", "content"), cwd=tmp_path)


def test_rejects_symlink_target(tmp_path):
    init_repo(tmp_path)
    target = tmp_path / "target-link.txt"
    try:
        target.symlink_to(tmp_path / "tracked.txt")
    except OSError as exc:
        pytest.skip(f"Symlink creation is unavailable: {exc}")

    with pytest.raises(PatchError, match="symlink"):
        edits.apply_patch(search_block("target-link.txt", "tracked", "changed"), cwd=tmp_path)


def test_rejects_ignored_files(tmp_path):
    init_repo(tmp_path)
    (tmp_path / ".gitignore").write_text("secret.txt\n", encoding="utf-8")
    (tmp_path / "secret.txt").write_text("secret", encoding="utf-8")
    with pytest.raises(PatchError, match="Git-ignored"):
        edits.apply_patch(search_block("secret.txt", "secret", "changed"), cwd=tmp_path)
    assert (tmp_path / "secret.txt").read_text(encoding="utf-8") == "secret"


@pytest.mark.parametrize("data", [b"\x00binary", b"\xffnot utf8"])
def test_rejects_binary_and_non_utf8_files(tmp_path, data):
    init_repo(tmp_path)
    (tmp_path / "tracked.txt").write_bytes(data)
    with pytest.raises(PatchError, match="binary|non-UTF-8"):
        edits.apply_patch(search_block("tracked.txt", "x", "y"), cwd=tmp_path)


def test_rejects_patch_that_would_create_binary_file(tmp_path):
    init_repo(tmp_path)
    with pytest.raises(PatchError, match="would create a binary file"):
        edits.apply_patch(search_block("new.txt", "", "bad\x00content"), cwd=tmp_path)
    assert not (tmp_path / "new.txt").exists()


def test_dry_run_validates_without_writing_or_checkpointing(tmp_path):
    init_repo(tmp_path)
    result = edits.apply_patch(
        search_block("tracked.txt", "tracked", "changed"), cwd=tmp_path, dry_run=True
    )
    assert result.dry_run
    assert result.checkpoint_id is None
    assert (tmp_path / "tracked.txt").read_text(encoding="utf-8") == "tracked\n"


def test_rolls_back_prior_files_after_mid_apply_failure(tmp_path, monkeypatch):
    init_repo(tmp_path)
    (tmp_path / "a.txt").write_text("a\n", encoding="utf-8")
    (tmp_path / "b.txt").write_text("b\n", encoding="utf-8")
    original_write = edits.atomic_write
    calls = 0

    def failing_write(path, data, mode=None):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("simulated disk failure")
        return original_write(path, data, mode)

    monkeypatch.setattr(edits, "atomic_write", failing_write)
    payload = search_block("a.txt", "a", "A") + search_block("b.txt", "b", "B")
    with pytest.raises(PatchError, match="Rollback restored"):
        edits.apply_patch(payload, cwd=tmp_path)

    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "a\n"
    assert (tmp_path / "b.txt").read_text(encoding="utf-8") == "b\n"