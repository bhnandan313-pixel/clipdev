import contextlib
import difflib
import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from .errors import GitError, LockError
from .fileops import atomic_unlink, atomic_write


@dataclass(frozen=True, slots=True)
class CheckpointInfo:
    id: int
    timestamp: str | None
    file_count: int
    paths: list[str]


def _git(
    root: Path,
    *args: str,
    env: dict[str, str] | None = None,
    input_bytes: bytes | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[bytes]:
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    result = subprocess.run(
        ["git", *args],
        cwd=root,
        env=merged_env,
        input=input_bytes,
        capture_output=True,
        check=False,
    )
    if check and result.returncode:
        stderr = result.stderr.decode("utf-8", errors="replace").strip()
        command = "git " + " ".join(args)
        raise GitError(f"{command} failed: {stderr or 'unknown Git error'}")
    return result


def find_repo_root(cwd: Path | None = None) -> Path:
    start = (cwd or Path.cwd()).resolve()
    result = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=start,
        capture_output=True,
        check=False,
    )
    if result.returncode:
        stderr = result.stderr.decode("utf-8", errors="replace").strip()
        raise GitError(f"Not inside a Git repository: {stderr or start}")
    try:
        return Path(os.fsdecode(result.stdout).strip()).resolve(strict=True)
    except OSError as exc:
        raise GitError(f"Could not resolve the Git repository root: {exc}") from exc


def git_path(root: Path, path: str) -> Path:
    result = _git(root, "rev-parse", "--git-path", path)
    value = Path(os.fsdecode(result.stdout).strip())
    return (root / value).resolve() if not value.is_absolute() else value.resolve()


@contextlib.contextmanager
def repository_lock(root: Path) -> Iterator[None]:
    lock_path = git_path(root, "clipdev.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        descriptor = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError as exc:
        raise LockError(
            f"Another clipdev run holds the repository lock: {lock_path}. "
            "If no clipdev process is running, remove this stale lock manually."
        ) from exc
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as lock_file:
            lock_file.write(f"pid={os.getpid()}\n")
            lock_file.flush()
            os.fsync(lock_file.fileno())
        yield
    finally:
        try:
            lock_path.unlink()
        except FileNotFoundError:
            pass


def _snapshot_tree(root: Path) -> tuple[str, str | None]:
    descriptor, index_name = tempfile.mkstemp(prefix="clipdev-index-")
    os.close(descriptor)
    os.unlink(index_name)
    env = {"GIT_INDEX_FILE": index_name}
    try:
        head = _git(root, "rev-parse", "--verify", "HEAD", check=False)
        parent = head.stdout.decode("ascii").strip() if head.returncode == 0 else None
        if parent:
            _git(root, "read-tree", parent, env=env)
        else:
            _git(root, "read-tree", "--empty", env=env)
        _git(root, "add", "-A", env=env)
        tree = _git(root, "write-tree", env=env).stdout.decode("ascii").strip()
        return tree, parent
    finally:
        try:
            os.unlink(index_name)
        except FileNotFoundError:
            pass


def _new_id(root: Path, manifest_dir: Path) -> int:
    identifiers = []
    if manifest_dir.exists():
        for manifest in manifest_dir.glob("*.json"):
            if manifest.stem.isdecimal():
                identifiers.append(int(manifest.stem))
    refs = _git(root, "for-each-ref", "--format=%(refname)", "refs/clipdev/ckpt").stdout
    for ref in refs.decode("utf-8", errors="replace").splitlines():
        match = re.fullmatch(r"refs/clipdev/ckpt/(\d+)/before", ref)
        if match:
            identifiers.append(int(match.group(1)))
    return max(identifiers, default=0) + 1


def _hash_blob(root: Path, content: bytes) -> str:
    return _git(root, "hash-object", "-w", "--stdin", input_bytes=content).stdout.decode(
        "ascii"
    ).strip()


def create_checkpoint(root: Path, originals: list[dict[str, object]]) -> dict[str, object]:
    manifest_dir = git_path(root, "clipdev/checkpoints")
    manifest_dir.mkdir(parents=True, exist_ok=True)
    checkpoint_id = _new_id(root, manifest_dir)
    tree, head = _snapshot_tree(root)
    env = {
        "GIT_AUTHOR_NAME": "clipdev",
        "GIT_AUTHOR_EMAIL": "clipdev@localhost",
        "GIT_COMMITTER_NAME": "clipdev",
        "GIT_COMMITTER_EMAIL": "clipdev@localhost",
    }
    commit_args = ["commit-tree", tree]
    if head:
        commit_args.extend(["-p", head])
    before_commit = _git(
        root, *commit_args, env=env, input_bytes=b"clipdev pre-edit snapshot\n"
    ).stdout.decode("ascii").strip()
    reference = f"refs/clipdev/ckpt/{checkpoint_id}/before"
    object_format = _git(root, "rev-parse", "--show-object-format").stdout.decode(
        "ascii"
    ).strip()

    files = []
    for original in originals:
        existed = bool(original["existed"])
        content = original["bytes"]
        if not isinstance(content, bytes):
            raise TypeError("checkpoint content must be bytes")
        files.append(
            {
                "path": str(original["path"]),
                "before_existed": existed,
                "before_blob": _hash_blob(root, content) if existed else None,
                "before_sha256": hashlib.sha256(content).hexdigest() if existed else None,
                "before_mode": original["mode"] if existed else None,
                "after_sha256": None,
                "after_mode": None,
            }
        )
    zero_oid = "0" * (64 if object_format == "sha256" else 40)
    _git(root, "update-ref", reference, before_commit, zero_oid)
    return {
        "id": checkpoint_id,
        "timestamp": datetime.now(UTC).isoformat(),
        "status": "applying",
        "before_ref": reference,
        "paths": files,
    }


def _manifest_path(root: Path, checkpoint_id: int) -> Path:
    return git_path(root, f"clipdev/checkpoints/{checkpoint_id}.json")


def save_manifest(root: Path, manifest: dict[str, object]) -> None:
    path = _manifest_path(root, int(manifest["id"]))
    data = json.dumps(manifest, indent=2, sort_keys=True).encode("utf-8") + b"\n"
    atomic_write(path, data, 0o600)


def remove_checkpoint(root: Path, checkpoint_id: int) -> None:
    reference = f"refs/clipdev/ckpt/{checkpoint_id}/before"
    _git(root, "update-ref", "-d", reference, check=True)
    atomic_unlink(_manifest_path(root, checkpoint_id))


def _load_manifests(root: Path) -> list[dict[str, object]]:
    manifest_dir = git_path(root, "clipdev/checkpoints")
    if not manifest_dir.exists():
        return []
    manifests = []
    for path in manifest_dir.glob("*.json"):
        if not path.stem.isdecimal():
            continue
        try:
            manifest = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise GitError(f"Could not read checkpoint manifest {path}: {exc}") from exc
        if not isinstance(manifest, dict) or manifest.get("id") != int(path.stem):
            raise GitError(f"Invalid checkpoint manifest: {path}")
        if manifest.get("status") not in {"applied", "undone"}:
            raise GitError(f"Checkpoint manifest has an invalid status: {path}")
        if not isinstance(manifest.get("paths"), list):
            raise GitError(f"Checkpoint manifest has no paths list: {path}")
        manifests.append(manifest)
    return manifests


def _safe_manifest_path(root: Path, relative: str) -> Path:
    from .edits import resolve_target

    return resolve_target(root, relative)


def _current_state(path: Path) -> tuple[bool, bytes | None, int | None]:
    if path.is_symlink():
        raise GitError(f"Refusing to undo through a symlink: {path}")
    try:
        info = path.stat()
    except FileNotFoundError:
        return False, None, None
    if not stat.S_ISREG(info.st_mode):
        raise GitError(f"Refusing to undo a non-regular file: {path}")
    return True, path.read_bytes(), stat.S_IMODE(info.st_mode)


def _restore(
    path: Path, existed: bool, content: bytes | None, mode: int | None
) -> None:
    if existed:
        if content is None:
            raise GitError(f"Checkpoint is missing content for {path}")
        atomic_write(path, content, mode)
    else:
        atomic_unlink(path)


def undo_checkpoint(
    root: Path, checkpoint_id: int | None = None, force: bool = False
) -> tuple[int, list[str]]:
    manifests = _load_manifests(root)
    applied = [m for m in manifests if m["status"] == "applied"]
    if checkpoint_id is None:
        if not applied:
            raise GitError("There are no applied checkpoints to undo.")
        manifest = max(applied, key=lambda item: int(item["id"]))
    else:
        matches = [m for m in manifests if int(m["id"]) == checkpoint_id]
        if not matches:
            raise GitError(f"Checkpoint {checkpoint_id} does not exist.")
        manifest = matches[0]
        if manifest["status"] != "applied":
            raise GitError(f"Checkpoint {checkpoint_id} has already been undone.")

    files = manifest["paths"]
    if not files:
        raise GitError(f"Checkpoint {manifest['id']} contains no paths.")

    states: list[tuple[dict[str, object], Path, bool, bytes | None, int | None]] = []
    conflicts = []
    for entry in files:
        if not isinstance(entry, dict):
            raise GitError(f"Checkpoint {manifest['id']} contains an invalid path entry.")
        relative = entry.get("path")
        if not isinstance(relative, str):
            raise GitError(f"Checkpoint {manifest['id']} contains an invalid path.")
        path = _safe_manifest_path(root, relative)
        existed, content, mode = _current_state(path)
        actual_hash = hashlib.sha256(content).hexdigest() if content is not None else None
        if (
            actual_hash != entry.get("after_sha256")
            or mode != entry.get("after_mode")
            or not existed
        ):
            conflicts.append(relative)
        states.append((entry, path, existed, content, mode))
    if conflicts and not force:
        raise GitError(
            f"Undo refused because these patched paths changed or vanished: "
            f"{', '.join(conflicts)}. Review them or rerun with --force."
        )

    backups = [(path, existed, content, mode) for _, path, existed, content, mode in states]
    attempted: list[Path] = []
    try:
        for entry, path, _, _, _ in states:
            attempted.append(path)
            if bool(entry.get("before_existed")):
                blob = entry.get("before_blob")
                if not isinstance(blob, str):
                    raise GitError(f"Checkpoint is missing the prior blob for {entry['path']}.")
                content = _git(root, "cat-file", "blob", blob).stdout
                expected_hash = entry.get("before_sha256")
                if hashlib.sha256(content).hexdigest() != expected_hash:
                    raise GitError(
                        f"Checkpoint content hash does not match its manifest for "
                        f"{entry['path']}."
                    )
                _restore(
                    path,
                    True,
                    content,
                    int(entry["before_mode"]) if entry.get("before_mode") is not None else None,
                )
            else:
                _restore(path, False, None, None)
        manifest["status"] = "undone"
        save_manifest(root, manifest)
    except Exception as exc:
        rollback_errors = []
        backup_by_path = {
            path: (existed, content, mode)
            for path, existed, content, mode in backups
        }
        for path in reversed(attempted):
            existed, content, mode = backup_by_path[path]
            try:
                _restore(path, existed, content, mode)
            except OSError as rollback_exc:
                rollback_errors.append(f"{path}: {rollback_exc}")
        if rollback_errors:
            raise GitError(
                f"Undo failed: {exc}. Rollback also failed for: "
                + "; ".join(rollback_errors)
            ) from exc
        raise GitError(f"Undo failed and original files were restored: {exc}") from exc
    return int(manifest["id"]), [str(entry["path"]) for entry in files]


def gc_checkpoints(root: Path, keep: int = 50) -> list[int]:
    if keep < 0:
        raise GitError("--keep must be zero or greater.")
    manifests = sorted(_load_manifests(root), key=lambda item: int(item["id"]))
    removed = []
    old_manifests = manifests[:-keep] if keep else manifests
    for manifest in old_manifests:
        checkpoint_id = int(manifest["id"])
        remove_checkpoint(root, checkpoint_id)
        removed.append(checkpoint_id)
    return removed


def list_checkpoints(repo_root: Path, *, limit: int = 20) -> list[CheckpointInfo]:
    if limit < 0:
        raise ValueError("Checkpoint limit must be zero or greater.")
    manifests = sorted(
        _load_manifests(repo_root),
        key=lambda item: int(item["id"]),
        reverse=True,
    )
    checkpoints = []
    for manifest in manifests[:limit]:
        paths = []
        for entry in manifest["paths"]:
            if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
                raise GitError(
                    f"Checkpoint {manifest['id']} contains an invalid path entry."
                )
            paths.append(entry["path"])
        timestamp = manifest.get("timestamp")
        checkpoints.append(
            CheckpointInfo(
                id=int(manifest["id"]),
                timestamp=timestamp if isinstance(timestamp, str) else None,
                file_count=len(paths),
                paths=paths,
            )
        )
    return checkpoints


def diff_checkpoint(
    repo_root: Path, checkpoint_id: int | str | None = None
) -> str:
    manifests = _load_manifests(repo_root)
    if checkpoint_id is None:
        if not manifests:
            raise GitError("No checkpoints found.")
        manifest = max(manifests, key=lambda item: int(item["id"]))
    else:
        try:
            numeric_id = int(checkpoint_id)
        except (TypeError, ValueError) as exc:
            raise GitError(f"Invalid checkpoint ID: {checkpoint_id!r}.") from exc
        manifest = next(
            (item for item in manifests if int(item["id"]) == numeric_id), None
        )
        if manifest is None:
            raise GitError(f"Checkpoint {numeric_id} does not exist.")

    output: list[str] = []
    for entry in manifest["paths"]:
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            raise GitError(
                f"Checkpoint {manifest['id']} contains an invalid path entry."
            )
        relative = entry["path"]
        path = _safe_manifest_path(repo_root, relative)
        before_existed = entry.get("before_existed")
        if not isinstance(before_existed, bool):
            raise GitError(
                f"Checkpoint {manifest['id']} has invalid prior state for {relative!r}."
            )
        if before_existed:
            blob = entry.get("before_blob")
            if not isinstance(blob, str):
                raise GitError(
                    f"Checkpoint {manifest['id']} is missing the prior blob for "
                    f"{relative!r}."
                )
            before_bytes = _git(repo_root, "cat-file", "blob", blob).stdout
        else:
            before_bytes = b""

        after_existed, after_bytes, _ = _current_state(path)
        if after_bytes is None:
            after_bytes = b""
        try:
            before_text = before_bytes.decode("utf-8")
            after_text = after_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise GitError(
                f"Cannot display a text diff for non-UTF-8 checkpoint path "
                f"{relative!r}."
            ) from exc

        diff_lines = difflib.unified_diff(
            before_text.splitlines(keepends=True),
            after_text.splitlines(keepends=True),
            fromfile=f"a/{relative}" if before_existed else "/dev/null",
            tofile=f"b/{relative}" if after_existed else "/dev/null",
        )
        output.extend(diff_lines)
    return "".join(output)