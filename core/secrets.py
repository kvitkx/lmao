"""Reads provider API keys from a mounted secrets directory.

The directory is configured with `LMAO_SECRETS_DIR`. Each file inside the
directory uses the same name as the environment variable of the provider, for
example `LMAO_SECRET_OPENAI`.
"""

import os
import re
from collections.abc import Mapping

from . import fields

SECRETS_DIR_ENV = "LMAO_SECRETS_DIR"
_SECRET_NAME_RE = re.compile(r"LMAO_SECRET_[A-Z0-9_]+")
# Allow room for one trailing CRLF line ending before trimming.
_MAX_SECRET_BYTES = fields.MAX_KEY_LENGTH + 2


class SecretError(Exception):
    """Raised when a configured secret cannot be read or validated.

    `reason` is safe to show to a client. It must never contain secret
    material, a file path, or the text of another exception.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def read_mounted(name: str, env: Mapping[str, str] | None = None) -> str | None:
    """Reads one secret file from `LMAO_SECRETS_DIR`.

    Args:
        name: Secret name, such as `LMAO_SECRET_OPENAI`.
        env: Environment mapping. Defaults to `os.environ`.

    Returns:
        The secret value, or `None` when `LMAO_SECRETS_DIR` is unset or the
        named file is absent from a readable directory.

    Raises:
        SecretError: If the secret name is invalid, the directory cannot be
            listed, or the file is unreadable, oversized, empty, or malformed.
    """
    source_env = os.environ if env is None else env
    root = source_env.get(SECRETS_DIR_ENV)
    if not root:
        return None
    if not _SECRET_NAME_RE.fullmatch(name):
        raise SecretError("invalid secret name")
    try:
        # Listing distinguishes a broken directory from an absent file.
        if name not in os.listdir(root):
            return None
        with open(os.path.join(root, name), "rb") as f:
            raw = f.read(_MAX_SECRET_BYTES + 1)
    except OSError as e:
        raise SecretError(f"cannot read {name} from {SECRETS_DIR_ENV}") from e

    if len(raw) > _MAX_SECRET_BYTES:
        raise SecretError(f"{name} is too large")
    raw = raw.removesuffix(b"\n").removesuffix(b"\r")
    if len(raw) > fields.MAX_KEY_LENGTH:
        raise SecretError(f"{name} is too large")
    if not raw or any(b < 0x21 or b > 0x7E for b in raw):
        raise SecretError(f"{name} is empty or contains invalid characters")
    return raw.decode("ascii")
