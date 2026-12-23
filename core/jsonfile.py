"""Reading and writing the JSON files the server keeps on disk.

Pure module: no app state and no model calls. The pipeline (run files) and the
API (run files, titles) share these two functions.
"""

import json
import os


def read_json(path: str) -> dict | None:
    """Reads a JSON object from disk.

    Args:
        path (str): The file to read.

    Returns:
        dict | None: The object, or None if the file is missing, unreadable,
            not valid JSON or not a JSON object.
    """
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def write_json(path: str, data: dict) -> None:
    """Writes through a temporary file: a crash never leaves half a file."""
    temporary = f"{path}.tmp"
    with open(temporary, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(temporary, path)


def write_private_json(path: str, data: dict) -> None:
    """Writes through a temporary file that only the owner can read.

    The data is flushed to disk before the file replaces the old one: a crash or
    a power loss leaves the old file or the new one, never half of a file, and
    the permissions are right from the first byte.
    """
    os.makedirs(os.path.dirname(path) or ".", mode=0o700, exist_ok=True)
    temporary = f"{path}.tmp"
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.chmod(temporary, 0o600)  # a leftover temporary file may be more open
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(temporary, path)
