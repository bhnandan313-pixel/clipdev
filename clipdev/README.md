# clipdev

Local-first clipboard coding bridge with Git-backed checkpoints, strict patch parsing, safe context bundling, and post-apply verification.

`clipdev` lets you bundle repository context or failing test logs for any web chat assistant, apply the returned patch atomically with Git checkpoints (`refs/clipdev/ckpt/`), verify the result, and roll back cleanly on failure.

## Install

Requires Python 3.12+ and Git.

```powershell
uv tool install --editable .
```

Runtime dependencies are minimal: `pyperclip` and `rich` (TOML config uses stdlib `tomllib`).

## Quick workflow

```powershell
# 1. Detect project stack and create .clipdev.toml
clipdev init

# 2. Check environment, config, executables, and tracked-file hygiene
clipdev doctor

# 3. Bundle failing build/test/lint errors (plus referenced files and 1-hop imports)
clipdev fix --target test

# 4. Watch clipboard for the assistant's reply and apply with verification + rollback
clipdev watch --verify --verify-target test --rollback-on-fail
```

## Commands

| Command | Purpose |
| --- | --- |
| `clipdev init [--force]` | Detect stack (`python`, `node`, `gradle`, `rust`, `go`, `generic`) and write `.clipdev.toml`. |
| `clipdev pack [PATHS...] [--task TEXT] [--diff] [--staged] [--ref REF] [--yes] [--dry-run] [--out PATH]` | Bundle selected files or `git diff` into a prompt marked with `<!-- clipdev:prompt -->`. |
| `clipdev fix [--target build\|test\|lint] [--cmd ...] [--task TEXT] [--yes] [--dry-run] [--out PATH]` | Run a command; on failure, parse errors, auto-include referenced files and 1-hop local imports (Python/JS/TS), and copy a repair prompt. |
| `clipdev apply [--clipboard\|--file PATH] [--verify\|--no-verify] [--verify-target build\|test\|lint] [--rollback-on-fail]` | Parse and apply a single patch atomically with a Git checkpoint. |
| `clipdev watch [--verify\|--no-verify] [--verify-target build\|test\|lint] [--rollback-on-fail]` | Watch clipboard for replies, ignore outgoing prompt sentinels and self-writes, and apply valid patches. |
| `clipdev log [--limit N]` | List stored checkpoints newest-first. |
| `clipdev diff [CHECKPOINT_ID]` | Show unified diff between a checkpoint snapshot and the working tree. |
| `clipdev undo [CHECKPOINT_ID]` | Safely undo a checkpoint without clobbering unrelated changes. |
| `clipdev gc` | Prune old Clipdev checkpoints. |
| `clipdev doctor [--strict]` | Check Python, clipboard backend, Git repo, `.clipdev.toml`, command executables, tracked secrets/bytecode, and checkpoint refs. |

## Configuration (`.clipdev.toml`)

```toml
project_type = "python"
build_cmd = []
test_cmd = ["uv", "run", "pytest"]
lint_cmd = ["uv", "run", "ruff", "check", "."]
exclude_globs = []
max_file_bytes = 64000
max_bundle_bytes = 250000
max_error_lines = 120
verify_after_apply = false
```

Commands are argv arrays executed with `shell=False` and resolved via `shutil.which` so Windows shims (`npm.cmd`, `pytest.exe`, `gradlew.bat`) work directly.

## Safety guarantees

- **Mandatory blocklists:** Secret patterns (`.env`, `.env.*`, `*.key`, `*.pem`, `*.keystore`, `*.jks`, `*.p12`, `*.pfx`, `local.properties`, `credentials*`, `secrets*`, `*id_rsa*`, `*id_ed25519*`, `google-services.json`, `*.tfstate*`) and generated/vendor directories (`node_modules/`, `build/`, `dist/`, `.gradle/`, `.venv/`, `venv/`, `__pycache__/`, `.pytest_cache/`, `.ruff_cache/`, `target/`, `.next/`, `coverage/`) are excluded from bundles and diffs even when tracked in Git.
- **Path & payload limits:** Symlinks, repo-escaping paths, binary/non-UTF-8 files, and payloads exceeding `max_file_bytes` / `max_bundle_bytes` are skipped and listed in the manifest table before copying.
- **Strict patch grammar:** Replies can be wrapped in one outer `clipdev` fenced code block (at least 5 backticks) so web Markdown renderers do not mangle markers. Inside it, exact 7-character `SEARCH`/`REPLACE` markers or `whole` fenced blocks are required; empty `SEARCH` is rejected for existing files, and unclosed or duplicate outer fences fail with zero writes.
- **Privacy-safe diagnostics:** `clipdev doctor` never reads or modifies clipboard contents.