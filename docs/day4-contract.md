# Day 4 contract

`clipdev doctor` reports the Python version, clipboard backend availability,
Git/repository status, `.clipdev.toml` validity, configured command
executables, tracked secret and bytecode files, and Clipdev checkpoint refs.
The clipboard probe is read-only: it checks for a usable backend and never reads
or modifies clipboard contents.

By default, failures exit with status 1 while warnings do not. `doctor --strict`
also exits with status 1 when warnings are present. Outside a Git repository,
the command still renders a report with Git marked as a failure.

`README.md` mirrors the implemented Day 1–4 CLI surface.
