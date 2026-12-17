import hashlib
import re
from typing import Protocol

import pyperclip

from .errors import ClipdevError

CLIPDEV_FENCE_LINE_RE = re.compile(r"^(`{3,})clipdev[ \t]*$", re.MULTILINE)


def has_clipdev_fence(text: str) -> bool:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    return CLIPDEV_FENCE_LINE_RE.search(normalized) is not None


class TransportUnavailableError(ClipdevError):
    """Clipboard access is unavailable or failed."""


class ClipboardTransport(Protocol):
    def read(self) -> str:
        ...

    def write(self, text: str) -> None:
        ...


class PyperclipTransport:
    def read(self) -> str:
        try:
            value = pyperclip.paste()
        except (pyperclip.PyperclipException, OSError) as exc:
            raise TransportUnavailableError(
                "Clipboard access failed. Install and configure a system clipboard "
                "backend, or use `clipdev apply --file` / `--stdin`."
            ) from exc
        if not isinstance(value, str):
            raise TransportUnavailableError("The clipboard backend did not return text.")
        return value

    def write(self, text: str) -> None:
        try:
            pyperclip.copy(text)
        except (pyperclip.PyperclipException, OSError) as exc:
            raise TransportUnavailableError(
                "Clipboard access failed. Install and configure a system clipboard "
                "backend before copying text."
            ) from exc


class MemoryTransport:
    def __init__(self, text: str = "") -> None:
        self.text = text
        self.writes: list[str] = []

    def read(self) -> str:
        return self.text

    def write(self, text: str) -> None:
        self.text = text
        self.writes.append(text)


class TrackedClipboardTransport:
    def __init__(self, transport: ClipboardTransport) -> None:
        self.transport = transport
        self.written_hashes: set[str] = set()

    def read(self) -> str:
        return self.transport.read()

    def write(self, text: str) -> None:
        self.transport.write(text)
        self.written_hashes.add(hashlib.sha256(text.encode("utf-8")).hexdigest())