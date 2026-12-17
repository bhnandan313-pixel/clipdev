import os
import stat
import uuid
from pathlib import Path


def atomic_write(path: Path, data: bytes, mode: int | None = None) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.parent / f".{path.name}.clipdev-{uuid.uuid4().hex}.tmp"
    descriptor = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            if mode is not None:
                os.chmod(temporary, stat.S_IMODE(mode))
            else:
                mode = stat.S_IMODE(os.fstat(stream.fileno()).st_mode)
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        return stat.S_IMODE(path.stat().st_mode)
    except BaseException:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
        raise


def atomic_unlink(path: Path) -> None:
    path.unlink(missing_ok=True)
