from __future__ import annotations

import io
import subprocess
import sys
from pathlib import Path

import pytest
from rich.console import Console

from clipdev import cli
from clipdev.bundle import (
    PROMPT_SENTINEL,
    build_bundle,
    deliver_bundle,
    get_exclusion_reason,
)
from clipdev.config import ClipdevConfig, load_config, write_config
from clipdev.detect import detect_project_config
from clipdev.edits import apply_patch, unwrap_clipdev_envelope
from clipdev.errors import PatchError
from clipdev.parsers import parse_error_output
from clipdev.runner import run_command
from clipdev.transport import MemoryTransport

MANGLED_BLOCKQUOTE_REPLY = """# app.py
<<<<<<< SEARCH
"hello"

"hello from clipdev"

> > > > > > > REPLACE
> > > > > >
> > > > > > >
> > > > >
> > > > > >
> > > >
> > > > >
> > >
> > > >
> >
> >
>
>

notes.md

```whole
- First item with inline context
- Second item with code:
  ```python
  print("hello from clipdev")
  ```

```
"""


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


def test_unwrap_clipdev_envelope_with_prose_and_nested_fences() -> None:
    payload = (
        "Here is your patch:\n\n"
        "`````clipdev\n"
        "notes.md\n"
        "````whole\n"
        "- item\n"
        "```python\n"
        "print(1)\n"
        "```\n"
        "````\n"
        "`````\n\n"
        "Done!"
    )
    inner = unwrap_clipdev_envelope(payload)
    assert inner.startswith("notes.md\n````whole\n")
    assert "```python\nprint(1)\n```" in inner
    assert "Here is your patch" not in inner
    assert "Done!" not in inner


def test_unwrap_clipdev_envelope_passthrough_and_sentinel() -> None:
    raw = "app.py\n<<<<<<< SEARCH\na\n=======\nb\n>>>>>>> REPLACE\n"
    assert unwrap_clipdev_envelope(raw) == raw

    sentinel = f"{PROMPT_SENTINEL}\n\n`````clipdev\nunclosed"
    assert unwrap_clipdev_envelope(sentinel) == sentinel


def test_unwrap_clipdev_envelope_rejects_unclosed_and_multiple() -> None:
    with pytest.raises(PatchError, match="Unclosed"):
        unwrap_clipdev_envelope("`````clipdev\napp.py\n")

    multiple = (
        "```clipdev\n"
        "a.py\n"
        "```\n"
        "text\n"
        "```clipdev\n"
        "b.py\n"
        "```\n"
    )
    with pytest.raises(PatchError, match="2"):
        unwrap_clipdev_envelope(multiple)


def test_detect_all_stacks(tmp_path: Path) -> None:
    py_uv = tmp_path / "py_uv"
    py_uv.mkdir()
    (py_uv / "uv.lock").write_text("", encoding="utf-8")
    assert detect_project_config(py_uv).test_cmd == ["uv", "run", "pytest"]

    node = tmp_path / "node"
    node.mkdir()
    (node / "package.json").write_text("{}", encoding="utf-8")
    assert detect_project_config(node).project_type == "node"

    gradle = tmp_path / "gradle"
    gradle.mkdir()
    (gradle / "gradlew").write_text("", encoding="utf-8")
    (gradle / "gradlew.bat").write_text("", encoding="utf-8")
    assert detect_project_config(gradle, is_windows=False).test_cmd == [
        "./gradlew",
        "test",
    ]
    assert detect_project_config(gradle, is_windows=True).test_cmd == [
        "gradlew.bat",
        "test",
    ]

    rust = tmp_path / "rust"
    rust.mkdir()
    (rust / "Cargo.toml").write_text("", encoding="utf-8")
    assert detect_project_config(rust).project_type == "rust"

    go = tmp_path / "go"
    go.mkdir()
    (go / "go.mod").write_text("", encoding="utf-8")
    assert detect_project_config(go).project_type == "go"

    generic = tmp_path / "generic"
    generic.mkdir()
    assert detect_project_config(generic).project_type == "generic"


def test_config_roundtrip_and_force_guard(tmp_path: Path) -> None:
    cfg = ClipdevConfig(
        project_type="python",
        test_cmd=["uv", "run", "pytest"],
        exclude_globs=["*.log"],
        max_file_bytes=4096,
    )
    write_config(tmp_path, cfg)
    assert load_config(tmp_path) == cfg

    with pytest.raises(FileExistsError):
        write_config(tmp_path, cfg, force=False)

    write_config(tmp_path, ClipdevConfig(project_type="go"), force=True)
    assert load_config(tmp_path).project_type == "go"


def test_bundle_exclusions_caps_and_delivery(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / ".gitignore").write_text("ignored.txt\n", encoding="utf-8")
    (repo / "ignored.txt").write_text("should ignore", encoding="utf-8")
    (repo / "app.py").write_text("print('ok')\n", encoding="utf-8")
    (repo / "ticks.md").write_text("`````\nfence\n`````\n", encoding="utf-8")
    (repo / ".env").write_text("SECRET=TOP_SECRET\n", encoding="utf-8")
    (repo / "bin.dat").write_bytes(b"\x00\x01\x02")
    (repo / "big.txt").write_text("x" * 500, encoding="utf-8")
    (repo / "node_modules").mkdir()
    (repo / "node_modules" / "pkg.js").write_text(
        "module.exports = {}\n", encoding="utf-8"
    )

    # Track .env and node_modules deliberately to prove mandatory blocklist overrides Git.
    _git(repo, "add", "-f", ".env", "node_modules/pkg.js")
    _git(repo, "add", ".gitignore", "app.py", "ticks.md", "bin.dat", "big.txt")

    cfg = ClipdevConfig(max_file_bytes=200, max_bundle_bytes=1500)
    bundle = build_bundle(repo, cfg, task="Check safety")

    included_paths = {item.path for item in bundle.included}
    skipped_map = {item.path: item.reason for item in bundle.skipped}

    assert "app.py" in included_paths
    assert "ticks.md" in included_paths
    assert "ignored.txt" not in included_paths
    assert ".env" not in included_paths
    assert "TOP_SECRET" not in bundle.prompt
    assert "secret pattern" in skipped_map[".env"]
    assert "excluded dir" in skipped_map["node_modules/pkg.js"]
    assert skipped_map["bin.dat"] == "binary file"
    assert "max_file_bytes" in skipped_map["big.txt"]
    assert bundle.prompt.startswith(f"{PROMPT_SENTINEL}\n")
    assert "exactly 6 backticks" in bundle.prompt

    mem = MemoryTransport()
    console = Console(record=True)
    assert not deliver_bundle(bundle, console=console, transport=mem, dry_run=True)
    assert mem.read() == ""

    assert not deliver_bundle(
        bundle, console=console, transport=mem, input_fn=lambda _p: "n"
    )
    assert mem.read() == ""

    out_file = tmp_path / "prompt.txt"
    assert deliver_bundle(bundle, console=console, out_path=out_file, yes=True)
    assert out_file.read_text(encoding="utf-8") == bundle.prompt

    assert deliver_bundle(bundle, console=console, transport=mem, yes=True)
    assert mem.read() == bundle.prompt


def test_get_exclusion_reason_blocks_unsafe_paths() -> None:
    assert get_exclusion_reason("../secret.py") == "unsafe path"
    assert get_exclusion_reason("/etc/passwd") == "unsafe path"
    assert get_exclusion_reason("dir\\.env") == "unsafe path"
    assert get_exclusion_reason("C:/Users/me/app.py") == "unsafe path"


def test_parsers_extract_refs_strip_ansi_and_cap_lines(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "src").mkdir()
    py_file = repo / "src" / "main.py"
    ts_file = repo / "src" / "index.ts"
    kt_dir = repo / "app" / "src"
    kt_dir.mkdir(parents=True)
    kt_file = kt_dir / "Main Screen.kt"
    for file in (py_file, ts_file, kt_file):
        file.write_text("line1\n", encoding="utf-8")

    py_log = (
        "\x1b[31mTraceback (most recent call last):\x1b[0m\n"
        f'  File "{py_file}", line 12, in run\n'
        '  File "/outside/stdlib/os.py", line 99, in helper\n'
        "AssertionError: boom\n"
    )
    parsed_py = parse_error_output(py_log, repo, max_error_lines=2)
    assert parsed_py.kind == "pytest"
    assert "\x1b[" not in parsed_py.excerpt
    assert [ref.path for ref in parsed_py.refs] == ["src/main.py"]
    assert len(parsed_py.excerpt.splitlines()) <= 2

    ts_log = "src/index.ts(7,3): error TS2322: Type 'string' is not assignable.\n"
    parsed_ts = parse_error_output(ts_log, repo)
    assert parsed_ts.kind == "node"
    assert parsed_ts.refs[0].path == "src/index.ts"
    assert parsed_ts.refs[0].line == 7

    kt_uri = kt_file.as_uri()
    kt_log = f"e: {kt_uri}:15:4: Unresolved reference: foo\n"
    parsed_kt = parse_error_output(kt_log, repo)
    assert parsed_kt.kind == "gradle"
    assert parsed_kt.refs[0].path == "app/src/Main Screen.kt"
    assert parsed_kt.refs[0].line == 15


def test_runner_states(tmp_path: Path) -> None:
    ok_res = run_command([sys.executable, "-c", "print('hello')"], tmp_path)
    assert ok_res.ok and "hello" in ok_res.output

    fail_res = run_command(
        [
            sys.executable,
            "-c",
            "import sys; print('\\x1b[31mboom\\x1b[0m'); sys.exit(2)",
        ],
        tmp_path,
    )
    assert not fail_res.ok
    assert fail_res.exit_code == 2
    assert "\x1b[" not in fail_res.output

    timeout_res = run_command(
        [sys.executable, "-c", "import time; time.sleep(2)"],
        tmp_path,
        timeout_s=0.1,
    )
    assert timeout_res.timed_out

    missing_res = run_command(["definitely-not-a-real-clipdev-bin-xyz"], tmp_path)
    assert missing_res.not_found


def test_end_to_end_fix_pipeline_excludes_referenced_secret(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    secret_file = repo / ".env"
    secret_file.write_text("TOKEN=DO_NOT_LEAK\n", encoding="utf-8")
    failing = repo / "fail_test.py"
    failing.write_text(
        "from pathlib import Path\n"
        f"print('File \"{secret_file}\", line 1')\n"
        "assert 1 == 2, 'math broke'\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-f", ".env", "fail_test.py")

    result = run_command([sys.executable, str(failing)], repo)
    assert not result.ok

    parsed = parse_error_output(result.output, repo, project_type="python")
    bundle = build_bundle(
        repo,
        ClipdevConfig(project_type="python"),
        task="Fix the failing test.",
        parsed_error=parsed,
        command_str="python fail_test.py",
        exit_code=result.exit_code,
    )
    memory = MemoryTransport()
    assert deliver_bundle(
        bundle, console=Console(record=True), transport=memory, yes=True
    )

    included = {file.path for file in bundle.included}
    assert "fail_test.py" in included
    assert ".env" not in included
    assert "DO_NOT_LEAK" not in memory.read()
    assert memory.read().startswith(f"{PROMPT_SENTINEL}\n")


def test_mangled_blockquote_reply_is_rejected_without_writes(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "app.py").write_text('"hello"\n', encoding="utf-8")
    (repo / "notes.md").write_text("original notes\n", encoding="utf-8")
    corpus = Path(__file__).parent / "corpus" / "gemini-unwrapped-blockquotes.txt"
    replies = [MANGLED_BLOCKQUOTE_REPLY]
    if corpus.is_file():
        replies.append(corpus.read_text(encoding="utf-8"))

    for reply in replies:
        before_app = (repo / "app.py").read_bytes()
        before_notes = (repo / "notes.md").read_bytes()
        with pytest.raises(PatchError):
            apply_patch(reply, cwd=repo)
        assert (repo / "app.py").read_bytes() == before_app
        assert (repo / "notes.md").read_bytes() == before_notes


def test_watch_parses_truncated_clipdev_envelope_and_keeps_watching(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path)
    app = repo / "app.py"
    app.write_text("before\n", encoding="utf-8")
    transport = MemoryTransport()
    replies = ["Prose before the patch\n```clipdev\napp.py\n"]
    sleep_count = 0
    output = io.StringIO()

    def update_clipboard(_interval: float) -> None:
        nonlocal sleep_count
        if sleep_count == len(replies):
            raise KeyboardInterrupt
        transport.text = replies[sleep_count]
        sleep_count += 1

    with pytest.raises(KeyboardInterrupt):
        cli._watch(
            transport,
            cwd=repo,
            console=Console(file=output, force_terminal=False),
            sleep_fn=update_clipboard,
        )

    assert "Patch rejected" in output.getvalue()
    assert "Unclosed `clipdev` outer fence" in output.getvalue()
    assert app.read_text(encoding="utf-8") == "before\n"


def test_init_pack_and_fix_cli_commands(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _init_repo(tmp_path)
    (repo / "app.py").write_text("print('ok')\n", encoding="utf-8")
    monkeypatch.chdir(repo)

    assert cli.main(["init"]) == 0
    assert (repo / ".clipdev.toml").is_file()
    assert cli.main(["pack", "app.py", "--dry-run"]) == 0
    assert cli.main(
        ["fix", "--cmd", sys.executable, "-c", "raise SystemExit(0)"]
    ) == 0


def test_fix_bundle_includes_local_imports_and_blocks_secret_import(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path)
    (repo / "calc.py").write_text(
        "def add(a, b):\n    return a - b\n", encoding="utf-8"
    )
    (repo / "secrets.py").write_text(
        "API_KEY = 'DO_NOT_LEAK'\n", encoding="utf-8"
    )
    (repo / "test_calc.py").write_text(
        "from calc import add\n"
        "import secrets\n"
        "assert add(2, 3) == 5, 'wrong sum'\n",
        encoding="utf-8",
    )
    (repo / "src").mkdir()
    (repo / "src" / "math.ts").write_text(
        "export const add = (a: number, b: number) => a - b;\n",
        encoding="utf-8",
    )
    (repo / "src" / "app.ts").write_text(
        "import { add } from './math';\nconsole.log(add(1, 2));\n",
        encoding="utf-8",
    )
    _git(
        repo,
        "add",
        "-f",
        "calc.py",
        "secrets.py",
        "test_calc.py",
        "src/math.ts",
        "src/app.ts",
    )

    res = run_command([sys.executable, "test_calc.py"], repo)
    assert not res.ok
    parsed = parse_error_output(res.output, repo, project_type="python")
    bundle = build_bundle(
        repo, ClipdevConfig(project_type="python"), parsed_error=parsed
    )
    included = {f.path for f in bundle.included}
    assert "test_calc.py" in included
    assert "calc.py" in included
    assert "secrets.py" not in included
    assert "DO_NOT_LEAK" not in bundle.prompt
    assert "Never use empty `SEARCH` on an existing file" in bundle.prompt

    ts_parsed = parse_error_output(
        "src/app.ts(2,1): error TS2304: fail\n", repo, project_type="node"
    )
    ts_bundle = build_bundle(
        repo, ClipdevConfig(project_type="node"), parsed_error=ts_parsed
    )
    ts_included = {f.path for f in ts_bundle.included}
    assert {"src/app.ts", "src/math.ts"} <= ts_included
