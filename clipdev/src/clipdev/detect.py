from __future__ import annotations

import os
from pathlib import Path

from .config import ClipdevConfig


def detect_project_config(
    repo_root: Path,
    *,
    is_windows: bool | None = None,
) -> ClipdevConfig:
    win = (os.name == "nt") if is_windows is None else is_windows

    if (repo_root / "uv.lock").is_file():
        return ClipdevConfig(
            project_type="python",
            build_cmd=[],
            test_cmd=["uv", "run", "pytest"],
            lint_cmd=["uv", "run", "ruff", "check", "."],
        )
    if (repo_root / "pyproject.toml").is_file():
        return ClipdevConfig(
            project_type="python",
            build_cmd=[],
            test_cmd=["pytest"],
            lint_cmd=["ruff", "check", "."],
        )

    if (repo_root / "package.json").is_file():
        return ClipdevConfig(
            project_type="node",
            build_cmd=["npm", "run", "build"],
            test_cmd=["npm", "test"],
            lint_cmd=["npm", "run", "lint"],
        )
    if (repo_root / "tsconfig.json").is_file():
        return ClipdevConfig(
            project_type="node",
            build_cmd=["npx", "tsc", "--noEmit"],
            test_cmd=[],
            lint_cmd=[],
        )

    gradle_markers = ("gradlew", "gradlew.bat", "build.gradle.kts", "build.gradle")
    if any((repo_root / name).is_file() for name in gradle_markers):
        if win and (repo_root / "gradlew.bat").is_file():
            exe = "gradlew.bat"
        elif not win and (repo_root / "gradlew").is_file():
            exe = "./gradlew"
        else:
            exe = "gradle"
        is_android = (
            repo_root / "app" / "src" / "main" / "AndroidManifest.xml"
        ).is_file() or (
            repo_root / "src" / "main" / "AndroidManifest.xml"
        ).is_file()
        test_task = "testDebugUnitTest" if is_android else "test"
        return ClipdevConfig(
            project_type="gradle",
            build_cmd=[exe, "build"],
            test_cmd=[exe, test_task],
            lint_cmd=[exe, "check"],
        )

    if (repo_root / "Cargo.toml").is_file():
        return ClipdevConfig(
            project_type="rust",
            build_cmd=["cargo", "build"],
            test_cmd=["cargo", "test"],
            lint_cmd=["cargo", "clippy"],
        )

    if (repo_root / "go.mod").is_file():
        return ClipdevConfig(
            project_type="go",
            build_cmd=["go", "build", "./..."],
            test_cmd=["go", "test", "./..."],
            lint_cmd=["go", "vet", "./..."],
        )

    return ClipdevConfig(project_type="generic")
