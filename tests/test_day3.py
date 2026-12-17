from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from rich.console import Console

from clipdev import cli
from clipdev.bundle import PROMPT_SENTINEL, build_bundle, collect_git_diff
from clipdev.checkpoint import GitError, diff_checkpoint, list_checkpoints
from clipdev.config import ClipdevConfig, write_config
from clipdev.edits import apply_patch
from clipdev.verify import run_post_apply_verification


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    return repo


def test_verify_skips_when_disabled_or_missing_command(tmp_path: Path) -> None:
    console = Console(record=True)
    cfg = ClipdevConfig(test_cmd=[sys.executable, "-c", "print('ok')"])
    off = run_post_apply_verification(tmp_path, cfg, console=console)
    assert not off.ran and off.ok and off.skipped_reason == "disabled"

    empty_cfg = ClipdevConfig(verify_after_apply=True, test_cmd=[])
    missing = run_post_apply_verification(tmp_path, empty_cfg, console=console)
    assert not missing.ran and missing.skipped_reason == "no command configured"


def test_verify_pass_fail_and_rollback(tmp_path: Path) -> None:
    console = Console(record=True)
    pass_cfg = ClipdevConfig(
        verify_after_apply=True,
        test_cmd=[sys.executable, "-c", "print('pass')"],
    )
    ok_res = run_post_apply_verification(tmp_path, pass_cfg, console=console)
    assert ok_res.ran and ok_res.ok

    rolled: list[bool] = []
    fail_cfg = ClipdevConfig(
        verify_after_apply=True,
        test_cmd=[
            sys.executable,
            "-c",
            "import sys; print('AssertionError'); sys.exit(1)",
        ],
    )
    fail_res = run_post_apply_verification(
        tmp_path,
        fail_cfg,
        rollback_on_fail=True,
        rollback_fn=lambda: rolled.append(True) or "Reverted ckpt 1.",
        console=console,
    )
    assert fail_res.ran and not fail_res.ok
    assert fail_res.rolled_back and rolled == [True]

    rolled_missing: list[bool] = []
    missing_bin_cfg = ClipdevConfig(
        verify_after_apply=True,
        test_cmd=["nonexistent-clipdev-verify-bin-xyz"],
    )
    not_found_res = run_post_apply_verification(
        tmp_path,
        missing_bin_cfg,
        rollback_on_fail=True,
        rollback_fn=lambda: rolled_missing.append(True) or "should not run",
        console=console,
    )
    assert not_found_res.ran and not not_found_res.rolled_back
    assert rolled_missing == []


def test_collect_git_diff_blocks_tracked_secret_and_validates_args(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path)
    (repo / ".env").write_text("TOKEN=OLD_SECRET\n", encoding="utf-8")
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "gone.py").write_text("temp = True\n", encoding="utf-8")
    _git(repo, "add", "-f", ".env", "app.py", "gone.py")
    _git(repo, "commit", "-m", "initial")

    (repo / ".env").write_text("TOKEN=NEW_SECRET\n", encoding="utf-8")
    (repo / "app.py").write_text("x = 2\n", encoding="utf-8")
    (repo / "gone.py").unlink()

    cfg = ClipdevConfig(project_type="python")
    diff_res = collect_git_diff(repo, cfg)
    assert "NEW_SECRET" not in diff_res.diff_text
    assert ".env" not in diff_res.safe_paths
    assert any(
        skipped.path == ".env" and "secret pattern" in skipped.reason
        for skipped in diff_res.skipped
    )
    assert "app.py" in diff_res.existing_safe_paths
    assert "gone.py" in diff_res.safe_paths
    assert "gone.py" not in diff_res.existing_safe_paths
    assert "-x = 1" in diff_res.diff_text and "+x = 2" in diff_res.diff_text

    with pytest.raises(ValueError, match="Cannot combine"):
        collect_git_diff(repo, cfg, staged=True, ref="HEAD")
    with pytest.raises(ValueError, match="Invalid git ref"):
        collect_git_diff(repo, cfg, ref="--output=evil")


def test_collect_git_diff_staged_ref_and_fence_sizing(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "doc.md").write_text("hello\n", encoding="utf-8")
    _git(repo, "add", "doc.md")
    _git(repo, "commit", "-m", "initial")

    (repo / "doc.md").write_text("`````\nblock\n`````\n", encoding="utf-8")
    _git(repo, "add", "doc.md")

    cfg = ClipdevConfig(project_type="generic")
    staged_res = collect_git_diff(repo, cfg, staged=True)
    assert staged_res.label == "Diff (staged)"
    assert "block" in staged_res.diff_text

    ref_res = collect_git_diff(repo, cfg, ref="HEAD")
    assert ref_res.label == "Diff (vs HEAD)"
    assert "block" in ref_res.diff_text

    bundle = build_bundle(
        repo,
        cfg,
        requested_paths=staged_res.existing_safe_paths,
        diff_text=staged_res.diff_text,
        diff_label=staged_res.label,
        pre_skipped=staged_res.skipped,
        task="Review staged diff",
    )
    assert bundle.prompt.startswith(f"{PROMPT_SENTINEL}\n")
    assert "## Diff (staged)" in bundle.prompt
    assert "exactly 6 backticks" in bundle.prompt


def test_collect_git_diff_pure_deletion_does_not_bundle_whole_repo(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path)
    (repo / "keep.py").write_text("keep = 1\n", encoding="utf-8")
    (repo / "drop.py").write_text("drop = 1\n", encoding="utf-8")
    _git(repo, "add", "keep.py", "drop.py")
    _git(repo, "commit", "-m", "initial")
    (repo / "drop.py").unlink()

    cfg = ClipdevConfig(project_type="python")
    diff_res = collect_git_diff(repo, cfg)
    assert diff_res.existing_safe_paths == []
    bundle = build_bundle(
        repo,
        cfg,
        requested_paths=diff_res.existing_safe_paths,
        diff_text=diff_res.diff_text,
        diff_label=diff_res.label,
        pre_skipped=diff_res.skipped,
    )
    assert bundle.included == []
    assert "drop.py" in bundle.prompt


def test_checkpoint_listing_is_newest_first_and_diff_is_read_only(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path)
    target = repo / "app.py"
    target.write_text("value = 1\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "initial")

    apply_patch(
        "app.py\n<<<<<<< SEARCH\nvalue = 1\n=======\nvalue = 2\n>>>>>>> REPLACE\n",
        cwd=repo,
    )
    apply_patch(
        "app.py\n<<<<<<< SEARCH\nvalue = 2\n=======\nvalue = 3\n>>>>>>> REPLACE\n",
        cwd=repo,
    )

    checkpoints = list_checkpoints(repo)
    assert [checkpoint.id for checkpoint in checkpoints] == [2, 1]
    assert checkpoints[0].timestamp
    assert checkpoints[0].file_count == 1
    assert checkpoints[0].paths == ["app.py"]
    assert [checkpoint.id for checkpoint in list_checkpoints(repo, limit=1)] == [2]

    diff_text = diff_checkpoint(repo, 1)
    assert "-value = 1" in diff_text
    assert "+value = 3" in diff_text
    assert target.read_text(encoding="utf-8") == "value = 3\n"

    with pytest.raises(GitError, match="does not exist"):
        diff_checkpoint(repo, 999)


def test_diff_checkpoint_handles_new_files_and_latest_default(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    apply_patch(
        "new.py\n<<<<<<< SEARCH\n=======\ncreated = True\n>>>>>>> REPLACE\n",
        cwd=repo,
    )

    diff_text = diff_checkpoint(repo)

    assert "new file" not in diff_text
    assert "+created = True" in diff_text
    assert list_checkpoints(repo)[0].paths == ["new.py"]


def test_apply_verification_failure_can_rollback_and_returns_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path)
    target = repo / "app.py"
    target.write_text("value = 1\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "initial")
    write_config(
        repo,
        ClipdevConfig(
            verify_after_apply=True,
            test_cmd=[sys.executable, "-c", "raise SystemExit(1)"],
        ),
    )
    patch_file = tmp_path / "reply.txt"
    patch_file.write_text(
        "app.py\n<<<<<<< SEARCH\nvalue = 1\n=======\nvalue = 2\n>>>>>>> REPLACE\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(repo)

    exit_code = cli.main(
        ["apply", "--file", str(patch_file), "--rollback-on-fail"]
    )

    assert exit_code == 1
    assert target.read_text(encoding="utf-8") == "value = 1\n"
