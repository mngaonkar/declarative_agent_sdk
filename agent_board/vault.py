"""
Secrets the board keeps: model entries' API keys (AC-VAULT-*).

Encrypted with a key that lives beside the database, in ``secret.key`` (0600),
created on first use. A copy of control.db on its own — a backup, a file
shared to debug something — then holds no usable key. Anyone who can read
both files can decrypt; the point is that the database alone is not enough,
and that a key is never written anywhere in the clear.
"""

from __future__ import annotations

import os
import threading
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

KEY_FILE = "secret.key"


class VaultError(ValueError):
    """
    A stored secret cannot be decrypted (the key file changed or is gone).
    A ValueError, so a route reports it to the page as a 400 with its message.
    """


class Vault:
    def __init__(self, directory: str | os.PathLike) -> None:
        self.path = Path(directory) / KEY_FILE
        self._fernet: Fernet | None = None
        self._lock = threading.Lock()

    def _cipher(self) -> Fernet:
        with self._lock:
            if self._fernet is None:
                self._fernet = Fernet(self._load_or_create())
            return self._fernet

    def _load_or_create(self) -> bytes:
        if self.path.exists():
            return self.path.read_bytes().strip()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        key = Fernet.generate_key()
        # O_EXCL: two boards starting at once cannot each write their own key
        # and leave half the secrets unreadable.
        try:
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            return self.path.read_bytes().strip()
        with os.fdopen(fd, "wb") as handle:
            handle.write(key)
        return key

    def encrypt(self, secret: str) -> str:
        """The stored form of ``secret``; '' stays '' (no secret)."""
        if not secret:
            return ""
        return self._cipher().encrypt(secret.encode("utf-8")).decode("ascii")

    def decrypt(self, token: str) -> str:
        if not token:
            return ""
        try:
            return self._cipher().decrypt(token.encode("ascii")).decode("utf-8")
        except (InvalidToken, ValueError) as exc:
            raise VaultError(
                f"a stored key cannot be decrypted with {self.path} — was the key "
                "file replaced? Enter the key again on the Models tab") from exc
