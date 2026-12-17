# Day 1 contract

Day 1 supports only `apply`, `watch`, `undo`, and `gc`. Patch input is a strict UTF-8
text format: an exact SEARCH/REPLACE block or a `whole` fenced block preceded
immediately by its relative POSIX file path. Outgoing prompts beginning with
`<!-- clipdev:prompt -->` are ignored. Ambiguous matches, malformed or truncated
blocks, elisions, unsafe paths, ignored files, binary/non-UTF-8 files, and
unconfirmed whole-file shrinkage greater than 60% are rejected before writes.

All patch blocks are validated before editing. A repository lock serializes
Clipdev operations; writes use same-directory temporary files and atomic replace,
with rollback on failure. Git snapshots use a temporary index and refs under
`refs/clipdev/ckpt/`; manifests retain pre-edit blobs and post-edit hashes. Undo
checks every patched path first, restores only those paths, and refuses changed
files unless `--force` is provided. It never resets `HEAD`, the real index, or the
whole worktree.

## Future-phase context security

Day 2–3 context packing must exclude secrets (`.env*`, `*.key`, `*.pem`,
`*.keystore`, `*.jks`, `local.properties`, and `credentials*`), generated
directories (`node_modules/`, `build/`, `.gradle/`, `.venv/`), binaries, and
oversized files by default. Always display a manifest of repository content
before copying it to the clipboard.
