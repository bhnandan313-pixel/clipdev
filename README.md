# clipdev

**A safe, local-first clipboard bridge between your code and any web AI chat assistant.**

Instead of manually copying files, pasting error logs, and carefully applying edits by hand, `clipdev` lets you:
1. **Bundle** the right files or failing errors onto your clipboard (automatically skipping secrets and junk folders).
2. **Paste** the bundle into ChatGPT, Claude, Gemini, or any web chat.
3. **Apply** the returned patch safely to your repo with automatic **Git checkpoints**, **test verification**, and **instant undo/rollback**.

---

## How it works

```text
  Your Repo (Git)
        │
        │  1. clipdev fix --target test   (or: clipdev pack)
        ▼
  ┌───────────────────────────┐
  │ Clipboard (Prompt Bundle) │ ──► You paste into any Web AI Chat
  │ <!-- clipdev:prompt -->   │
  └───────────────────────────┘
        ▲
        │  2. You copy the AI's reply
        │
  ┌───────────────────────────┐
  │ clipdev watch / apply     │ ◄── Ignores outgoing prompts & self-writes
  │                           │
  │  • Validates patch format │
  │  • Saves Git checkpoint   │
  │  • Applies edit atomically│
  │  • Runs verify (optional) │
  │  • Auto-rollback on fail  │
  └───────────────────────────┘
        │
        ▼
  Updated Code  (or undo anytime with: clipdev undo)
```

---

## What you need before starting

- **Python 3.12 or newer**
- **Git** installed and on your `PATH`
- **uv** (recommended for installing CLI tools cleanly): [Install uv](https://docs.astral.sh/uv/getting-started/installation/)

---

## Quick setup (2 minutes)

### 1. Clone and install `clipdev`

**Windows (PowerShell):**
```powershell
git clone https://github.com/bhnandan313-pixel/clipdev.git
cd clipdev
uv tool install --editable .
```

**macOS / Linux:**
```bash
git clone https://github.com/bhnandan313-pixel/clipdev.git
cd clipdev
uv tool install --editable .
```

> **Tip:** To confirm it worked, run:
> ```bash
> clipdev --help
> ```

### 2. Initialize inside your project

Go to any Git repository you want to work on and run:

```bash
cd path/to/your-project
clipdev init
clipdev doctor
```

- `clipdev init` detects your project type (`python`, `node`, `gradle`, `rust`, `go`, or `generic`) and creates a `.clipdev.toml` config file.
- `clipdev doctor` checks Python, your clipboard, Git, `.clipdev.toml`, your build/test/lint commands, and repo hygiene (tracked secrets or `.pyc` files).

---

## Everyday workflow (3 steps)

### Step 1: Put context or errors on your clipboard

**When a test or build is failing:**
```bash
clipdev fix --target test
```
This runs your test command, grabs the error lines, automatically includes the referenced files (and 1-hop local imports for Python/JS/TS), and copies the prompt to your clipboard.

**When you want to send specific files or changes:**
```bash
# Bundle specific files with a task note
clipdev pack src/app.py src/utils.py --task "Add input validation"

# Bundle your current uncommitted git diff
clipdev pack --diff --task "Review and simplify these changes"
```

> Add `--dry-run` to preview what will be included and skipped before anything touches your clipboard.

### Step 2: Paste into your AI chat and copy the reply

Paste the clipboard contents into your favorite web AI assistant. When it responds with a `clipdev` patch block, copy the response.

### Step 3: Apply safely

**Watch mode (hands-free):**
```bash
clipdev watch --verify --verify-target test --rollback-on-fail
```
Leave this running in a terminal. Every time you copy a valid AI reply, `clipdev`:
1. Saves a Git checkpoint (`refs/clipdev/ckpt/...`).
2. Applies the edit.
3. Runs your tests.
4. Keeps the change if tests pass, or **automatically rolls back** if tests fail.

**One-shot mode:**
```bash
clipdev apply --clipboard --verify --verify-target test --rollback-on-fail
```

---

## Checking history & undoing changes

```bash
# See all saved checkpoints (newest first)
clipdev log

# Preview what changed since the last checkpoint
clipdev diff

# Undo the latest checkpoint safely
clipdev undo

# Undo a specific checkpoint by ID
clipdev undo --id 2

# Clean up old checkpoints
clipdev gc
```

---

## Command cheat sheet

| Command | What it does |
| --- | --- |
| `clipdev init` | Detect your stack and create `.clipdev.toml`. |
| `clipdev doctor` | Check environment, clipboard, Git, commands, and repo hygiene. |
| `clipdev pack [PATHS...]` | Bundle files or `--diff` into a prompt on your clipboard. |
| `clipdev fix --target test` | Run `build`, `test`, or `lint` and bundle the failure + relevant files. |
| `clipdev apply --clipboard` | Apply one patch from the clipboard (or `--file PATH`). |
| `clipdev watch` | Watch the clipboard and auto-apply valid patches. |
| `clipdev log` | List saved Git checkpoints. |
| `clipdev diff [ID]` | Show unified diff for a checkpoint. |
| `clipdev undo [--id ID]` | Safely revert a checkpoint without touching unrelated edits. |
| `clipdev gc` | Prune old checkpoints. |
| `clipdev mcp` | Run the experimental MCP sidecar (install the optional `mcp` extra first). |

### Experimental MCP sidecar

Install the optional MCP dependencies with `uv tool install --editable ".[mcp]" --force`,
then run `clipdev mcp` for stdio transport. MCP tools can read repository files,
apply approved patches, run only the commands configured in `.clipdev.toml`, and
undo Clipdev checkpoints. The stdio transport uses TTY approval by default; GUI
hosts without a controlling terminal can opt into `--approval host`, which
auto-approves tool actions and should only be used with a trusted host.

For HTTP transport, use `clipdev mcp --transport http`. It binds to loopback by
default and prints a bearer token to stderr. Remote binds require the explicit
`--allow-remote-bind` flag.

---

## Configuration (`.clipdev.toml`)

`clipdev init` creates a simple config file like this:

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

- Commands are plain lists (no shell string parsing), so Windows tools like `npm.cmd`, `pytest.exe`, and `gradlew.bat` work out of the box.
- Set `verify_after_apply = true` if you want `apply` and `watch` to verify automatically every time without passing `--verify`.

---

## Built-in safety guardrails

- **Secrets are blocked automatically:** Files like `.env`, `.env.*`, `*.key`, `*.pem`, `*.keystore`, `local.properties`, `credentials*`, `secrets*`, `*id_rsa*`, and `*.tfstate*` are never bundled—even if tracked in Git.
- **Generated folders are skipped:** `node_modules/`, `build/`, `dist/`, `.gradle/`, `.venv/`, `__pycache__/`, `target/`, and similar directories are ignored.
- **Safe file rules:** Symlinks, paths outside the repo, binary files, and oversized payloads are skipped and shown in a summary table before copying.
- **Atomic patches:** If a patch is malformed, incomplete, or doesn't match your file exactly, **nothing is written**.
- **Privacy-friendly `doctor`:** `clipdev doctor` only checks if a clipboard backend exists—it never reads or changes your clipboard contents.

---

## Quick troubleshooting

| Problem | Fix |
| --- | --- |
| `clipdev` command not found | Re-run `uv tool install --editable .` and restart your terminal so the tools bin folder is on `PATH`. |
| `doctor` warns about missing commands | Edit `.clipdev.toml` to fill in `build_cmd`, `test_cmd`, or `lint_cmd`. |
| `pack` skipped a file you expected | Check the **Skipped** table in the terminal output (it may be too large, binary, or match a secret/generated rule). |
| Wrong patch applied | Run `clipdev undo` to revert cleanly. |
