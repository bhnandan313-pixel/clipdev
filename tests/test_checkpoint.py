import json
import subprocess

import pytest

from clipdev.checkpoint import (
    find_repo_root,
    gc_checkpoints,
    git_path,
    repository_lock,
    undo_checkpoint,
)
from clipdev.cli import main
from clipdev.edits import apply_patch
from clipdev.errors import GitError, LockError


def init_repo(path, commit=True):
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(
        ["git", "-C", str(path), "config", "user.name", "Test User"], check=True
    )
    subprocess.run(
        ["git", "-C", str(path), "config", "user.email", "test@example.com"],
        check=True,
    )
    if commit:
        (path / "target.txt").write_text("before\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(path), "add", "-A"], check=True)
        subprocess.run(
            ["git", "-C", str(path), "commit", "-qm", "initial"], check=True
        )


def patch(search, replacement):
    return (
        f"target.txt\n<<<<<<< SEARCH\n{search}\n=======\n{replacement}\n"
        ">>>>>>> REPLACE\n"
    )


def git_output(path, *args):
    return subprocess.run(
        ["git", "-C", str(path), *args],
        check=True,
        capture_output=True,
    ).stdout


def acquire_lock(path):
    with repository_lock(path):
        pass


def test_selective_undo_preserves_unrelated_changes_and_real_index(tmp_path):
    init_repo(tmp_path)
    (tmp_path / ".gitignore").write_text("ignored.txt\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", ".gitignore"], check=True)
    (tmp_path / "other.txt").write_text("dirty before patch\n", encoding="utf-8")
    (tmp_path / "untracked.txt").write_text("untracked before patch\n", encoding="utf-8")
    (tmp_path / "ignored.txt").write_text("ignored before patch\n", encoding="utf-8")
    index_path = git_path(tmp_path, "index")
    index_before = index_path.read_bytes()

    apply_patch(patch("before", "after"), cwd=tmp_path)
    (tmp_path / "later.txt").write_text("untracked after patch\n", encoding="utf-8")
    checkpoint_id, paths = undo_checkpoint(find_repo_root(tmp_path))

    assert checkpoint_id == 1
    assert paths == ["target.txt"]
    assert (tmp_path / "target.txt").read_text(encoding="utf-8") == "before\n"
    assert (tmp_path / "other.txt").read_text(encoding="utf-8") == "dirty before patch\n"
    assert (tmp_path / "untracked.txt").read_text(encoding="utf-8") == (
        "untracked before patch\n"
    )
    assert (tmp_path / "later.txt").read_text(encoding="utf-8") == (
        "untracked after patch\n"
    )
    assert (tmp_path / "ignored.txt").read_text(encoding="utf-8") == (
        "ignored before patch\n"
    )
    assert index_path.read_bytes() == index_before


def test_undo_refuses_changed_path_without_partial_restore(tmp_path):
    init_repo(tmp_path)
    (tmp_path / "second.txt").write_text("before second\n", encoding="utf-8")
    payload = patch("before", "after") + (
        "second.txt\n<<<<<<< SEARCH\nbefore second\n=======\nafter second\n"
        ">>>>>>> REPLACE\n"
    )
    apply_patch(payload, cwd=tmp_path)
    (tmp_path / "target.txt").write_text("user change\n", encoding="utf-8")

    with pytest.raises(GitError, match="target.txt"):
        undo_checkpoint(tmp_path)
    assert (tmp_path / "second.txt").read_text(encoding="utf-8") == "after second\n"
    assert (tmp_path / "target.txt").read_text(encoding="utf-8") == "user change\n"


def test_force_undo_restores_changed_file(tmp_path):
    init_repo(tmp_path)
    apply_patch(patch("before", "after"), cwd=tmp_path)
    (tmp_path / "target.txt").write_text("later edit\n", encoding="utf-8")

    undo_checkpoint(tmp_path, force=True)

    assert (tmp_path / "target.txt").read_text(encoding="utf-8") == "before\n"


def test_checkpoint_works_in_unborn_repository(tmp_path):
    init_repo(tmp_path, commit=False)
    apply_patch(
        "new.txt\n<<<<<<< SEARCH\n=======\ncreated\n>>>>>>> REPLACE\n", cwd=tmp_path
    )
    refs = git_output(tmp_path, "for-each-ref", "--format=%(refname)", "refs/clipdev/ckpt")
    assert b"refs/clipdev/ckpt/1/before" in refs

    undo_checkpoint(tmp_path)

    assert not (tmp_path / "new.txt").exists()


def test_repository_lock_rejects_concurrent_run(tmp_path):
    init_repo(tmp_path)
    with repository_lock(tmp_path):
        error = pytest.raises(LockError, acquire_lock, tmp_path)
    assert "Another clipdev run" in str(error.value)


def test_gc_removes_oldest_refs_and_manifests(tmp_path):
    init_repo(tmp_path)
    for before, after in [("before", "one"), ("one", "two"), ("two", "three")]:
        apply_patch(patch(before, after), cwd=tmp_path)

    with repository_lock(tmp_path):
        removed = gc_checkpoints(tmp_path, keep=1)

    assert removed == [1, 2]
    manifest_dir = git_path(tmp_path, "clipdev/checkpoints")
    assert sorted(path.name for path in manifest_dir.glob("*.json")) == ["3.json"]
    refs = git_output(tmp_path, "for-each-ref", "--format=%(refname)", "refs/clipdev/ckpt")
    assert refs.decode().splitlines() == ["refs/clipdev/ckpt/3/before"]


def test_checkpoint_manifest_contains_pre_edit_blob_and_hash(tmp_path):
    init_repo(tmp_path)
    apply_patch(patch("before", "after"), cwd=tmp_path)
    manifest_path = git_path(tmp_path, "clipdev/checkpoints/1.json")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    entry = manifest["paths"][0]

    assert manifest["status"] == "applied"
    assert manifest["before_ref"] == "refs/clipdev/ckpt/1/before"
    assert entry["before_existed"] is True
    assert entry["before_blob"]
    assert entry["before_sha256"]
    assert entry["after_sha256"]


def test_cli_apply_and_undo_end_to_end(tmp_path, monkeypatch):
    init_repo(tmp_path)
    patch_file = tmp_path / "reply.md"
    patch_file.write_text(patch("before", "after"), encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    assert main(["apply", "--file", str(patch_file)]) == 0
    assert (tmp_path / "target.txt").read_text(encoding="utf-8") == "after\n"
    assert main(["undo"]) == 0
    assert (tmp_path / "target.txt").read_text(encoding="utf-8") == "before\n"