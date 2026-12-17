class ClipdevError(Exception):
    """Base class for expected user-facing errors."""


class GitError(ClipdevError):
    """A Git command failed."""


class LockError(ClipdevError):
    """Another Clipdev process owns the repository lock."""


class PatchError(ClipdevError):
    """A patch could not be parsed, validated, applied, or rolled back."""
