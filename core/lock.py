"""Cross-process exclusive advisory lock for evaluation runners."""

import os
import sys

from .errors import LockBusy

LOCK_FILENAME = "runner.lock"
_WIN_OFFSET = 1 << 20  # Lock a byte past EOF so the PID stays readable.


def lock_path(data_dir: str) -> str:
    """Returns the runner lock file path for `data_dir`."""
    return os.path.join(data_dir, LOCK_FILENAME)


def read_lock_pid(path: str) -> int | None:
    """Reads the PID recorded in a lock file for display only."""
    try:
        with open(path, "rb") as handle:
            raw = handle.read(32).strip()
        return int(raw) if raw.isdigit() else None
    except OSError:
        return None


def _busy_message(path: str) -> str:
    pid = read_lock_pid(path)
    if pid is not None:
        return f"another runner holds {path} (pid {pid})"
    return f"another runner holds {path}"


class RunnerLock:
    """Exclusive OS advisory lock, automatically released on process death."""

    def __init__(self, path: str) -> None:
        self._path = path
        self._fd: int | None = None

    @property
    def path(self) -> str:
        return self._path

    def __enter__(self) -> "RunnerLock":
        parent = os.path.dirname(self._path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        fd = os.open(self._path, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            if sys.platform == "win32":
                import msvcrt

                os.lseek(fd, _WIN_OFFSET, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            raise LockBusy(_busy_message(self._path)) from None
        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, str(os.getpid()).encode("ascii"))
        self._fd = fd
        return self

    def __exit__(self, *exc) -> None:
        if self._fd is not None:
            # Closing releases the lock; never unlink (avoids inode races).
            os.close(self._fd)
            self._fd = None
