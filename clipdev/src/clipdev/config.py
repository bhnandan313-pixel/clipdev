from __future__ import annotations

import json
import os
import tempfile
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

CONFIG_FILENAME = ".clipdev.toml"


@dataclass(slots=True)
class ClipdevConfig:
    project_type: str = "generic"
    build_cmd: list[str] = field(default_factory=list)
    test_cmd: list[str] = field(default_factory=list)
    lint_cmd: list[str] = field(default_factory=list)
    exclude_globs: list[str] = field(default_factory=list)
    max_file_bytes: int = 64_000
    max_bundle_bytes: int = 250_000
    max_error_lines: int = 120
    verify_after_apply: bool = False


_VALID_PROJECT_TYPES = frozenset(
    {"python", "node", "gradle", "rust", "go", "generic"}
)


def _as_str_list(value: Any, key: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"{CONFIG_FILENAME}: '{key}' must be a list of strings.")
    return list(value)


def _as_pos_int(value: Any, key: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{CONFIG_FILENAME}: '{key}' must be a positive integer.")
    return value


def _as_bool(value: Any, key: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{CONFIG_FILENAME}: '{key}' must be a boolean.")  # noqa: TRY004
    return value


def load_config(repo_root: Path) -> ClipdevConfig:
    cfg_path = repo_root / CONFIG_FILENAME
    if not cfg_path.exists():
        return ClipdevConfig()

    try:
        raw = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ValueError(f"Failed to read {CONFIG_FILENAME}: {exc}") from exc

    cfg = ClipdevConfig()
    if "project_type" in raw:
        project_type = raw["project_type"]
        if not isinstance(project_type, str) or project_type not in _VALID_PROJECT_TYPES:
            allowed = ", ".join(sorted(_VALID_PROJECT_TYPES))
            raise ValueError(
                f"{CONFIG_FILENAME}: 'project_type' must be one of: {allowed}."
            )
        cfg.project_type = project_type
    if "build_cmd" in raw:
        cfg.build_cmd = _as_str_list(raw["build_cmd"], "build_cmd")
    if "test_cmd" in raw:
        cfg.test_cmd = _as_str_list(raw["test_cmd"], "test_cmd")
    if "lint_cmd" in raw:
        cfg.lint_cmd = _as_str_list(raw["lint_cmd"], "lint_cmd")
    if "exclude_globs" in raw:
        cfg.exclude_globs = _as_str_list(raw["exclude_globs"], "exclude_globs")
    if "max_file_bytes" in raw:
        cfg.max_file_bytes = _as_pos_int(raw["max_file_bytes"], "max_file_bytes")
    if "max_bundle_bytes" in raw:
        cfg.max_bundle_bytes = _as_pos_int(raw["max_bundle_bytes"], "max_bundle_bytes")
    if "max_error_lines" in raw:
        cfg.max_error_lines = _as_pos_int(raw["max_error_lines"], "max_error_lines")
    if "verify_after_apply" in raw:
        cfg.verify_after_apply = _as_bool(
            raw["verify_after_apply"], "verify_after_apply"
        )
    return cfg


def _toml_list(values: list[str]) -> str:
    return "[" + ", ".join(json.dumps(v) for v in values) + "]"


def render_config(cfg: ClipdevConfig) -> str:
    verify = "true" if cfg.verify_after_apply else "false"
    lines = [
        f"project_type = {json.dumps(cfg.project_type)}",
        f"build_cmd = {_toml_list(cfg.build_cmd)}",
        f"test_cmd = {_toml_list(cfg.test_cmd)}",
        f"lint_cmd = {_toml_list(cfg.lint_cmd)}",
        f"exclude_globs = {_toml_list(cfg.exclude_globs)}",
        f"max_file_bytes = {cfg.max_file_bytes}",
        f"max_bundle_bytes = {cfg.max_bundle_bytes}",
        f"max_error_lines = {cfg.max_error_lines}",
        f"verify_after_apply = {verify}",
    ]
    return "\n".join(lines) + "\n"


def write_config(
    repo_root: Path,
    cfg: ClipdevConfig,
    *,
    force: bool = False,
) -> Path:
    cfg_path = repo_root / CONFIG_FILENAME
    if cfg_path.exists() and not force:
        raise FileExistsError(
            f"{CONFIG_FILENAME} already exists. Pass --force to overwrite."
        )
    payload = render_config(cfg).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(dir=repo_root, prefix=".clipdev.toml.")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, cfg_path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
    return cfg_path
