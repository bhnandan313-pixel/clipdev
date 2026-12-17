# Day 3 contract

After `apply` or `watch`, `--verify` (or `.clipdev.toml`'s
`verify_after_apply = true`) runs the selected `--verify-target` (`build`, `test`,
or `lint`). `--rollback-on-fail` restores only the just-applied checkpoint when
verification fails and the verification command ran.

`pack --diff` bundles working-tree changes; use `--staged` for the index or
`--ref REF` to compare against a Git ref. Diff paths still pass through the
secret, generated-file, binary, symlink, and size filters before being included.

`log [--limit N]` lists saved Clipdev checkpoints newest-first. `diff
[CHECKPOINT_ID]` displays the unified diff from that checkpoint's saved
pre-patch files to their current working-tree contents.
