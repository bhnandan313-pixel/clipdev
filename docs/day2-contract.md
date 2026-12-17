# Day 2 contract

`clipdev` accepts one outer response fence tagged `clipdev`; it unwraps that
fence before applying the existing strict Day 1 patch grammar. An unclosed or
multiple outer fences are rejected, and inner patch markers and paths are not
repaired or normalized.

`.clipdev.toml` supports `project_type`, `build_cmd`, `test_cmd`, `lint_cmd`,
`exclude_globs`, `max_file_bytes`, `max_bundle_bytes`, `max_error_lines`, and
`verify_after_apply`. `init` detects a stack and writes this configuration;
`pack` builds a reviewed context bundle; `fix` runs a configured or explicit
build, test, or lint command and bundles failures.

Context packing must always exclude secret files, including `.env*`, `*.key`,
`*.pem`, `*.keystore`, `*.jks`, `local.properties`, and `credentials*`, plus
generated directories such as `node_modules/`, `build/`, `.gradle/`, and
`.venv/`. It also excludes binaries and oversized files by default and displays
the included/skipped manifest before copying repository content to the
clipboard.
