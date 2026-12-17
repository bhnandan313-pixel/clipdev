# Clipdev Architecture

This document describes the planned Clipdev package layout and the responsibility of each component. The day labels indicate the implementation sequence.

```text
clipdev/
├── .vscode/
│   ├── settings.json          # Auto-wires pytest, Ruff, and excludes noise
│   └── launch.json            # F5 debug configs for `clipdev watch` & tests
├── pyproject.toml             # uv project config + `clipdev` CLI entrypoint
├── .gitignore
├── README.md
├── src/
│   └── clipdev/
│       ├── __init__.py
│       ├── cli.py             # [Day 1] Entrypoint: watch, undo, init, task, fix, gc, mcp
│       ├── transport.py       # [Day 1] Clipboard poller + self-trigger SHA-256 guard
│       ├── edits.py           # [Day 1] SEARCH/REPLACE & whole-file parser + atomic writer
│       ├── checkpoint.py      # [Day 1] Safe Git temp-index snapshots + undo + gc
│       │
│       ├── config.py          # [Day 2] .clipdev.toml loader + defaults
│       ├── detect.py          # [Day 2] Auto-detect Gradle, npm, Cargo, pytest, Flutter
│       ├── runner.py          # [Day 2] Async build/test runner (stdout/stderr streaming)
│       ├── bundle.py          # [Day 2] Error deduplication, 8-error cap, +-15 line windows
│       ├── parsers/           # [Day 2] Stack-specific error extractors + generic file:line
│       │   ├── __init__.py
│       │   ├── kotlin_gradle.py
│       │   ├── tsc.py
│       │   ├── pytest.py
│       │   └── jvm_trace.py
│       │
│       ├── repomap.py         # [Day 3] Tree-sitter tags + PageRank + SQLite cache
│       ├── context.py         # [Day 3] Seed ranking, token budgeting, file manifest
│       ├── prompt.py          # [Day 3] Prompt assembly (role + STATE.md + format spec)
│       │
│       ├── state.py           # [Day 4] Tool-owned STATE.md + threads.json ledger
│       ├── roles/             # [Day 4] Prompt templates (arch, impl, debug, format_spec)
│       │   ├── arch.md
│       │   ├── impl.md
│       │   ├── debug.md
│       │   └── format_spec.md
│       │
│       ├── repair.py          # [Day 5] Optional local Ollama SEARCH re-anchor
│       ├── streams.py         # [Day 5] Ring buffer for adb logcat & Docker logs
│       └── mcp_server.py      # [Day 5] Thin MCP wrapper over the same core functions
└── tests/
    ├── corpus/                # [Day 1] Saved real Gemini/ChatGPT replies that break parsing
    ├── test_edits.py          # [Day 1] Parser & match-ladder tests
    ├── test_checkpoint.py     # [Day 1] Git snapshot & undo safety tests
    └── test_bundle.py         # [Day 2] Compiler & logcat parser tests
```
