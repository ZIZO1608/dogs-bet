"""Panel logins. The owner's password comes from the environment; cashiers live in the database (hashed)."""

import hashlib
import hmac
import secrets
import time
from dataclasses import dataclass, field

SESSION_SECONDS = 12 * 3600
MAX_FAILS = 5
FAIL_WINDOW = 15 * 60


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    return f"{salt.hex()}${_scrypt(password, salt).hex()}"


def check_password(password: str, stored: str) -> bool:
    salt, _, digest = stored.partition("$")
    return hmac.compare_digest(_scrypt(password, bytes.fromhex(salt)).hex(), digest)


def _scrypt(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1)


@dataclass
class Session:
    username: str
    is_owner: bool
    flash: str | None = None  # one message for the next page
    csrf: str = field(default_factory=lambda: secrets.token_urlsafe(24))
    expires: float = field(default_factory=lambda: time.monotonic() + SESSION_SECONDS)


class Sessions:
    """Kept in memory: a restart signs everybody out, and there is no signing key to leak."""

    def __init__(self) -> None:
        self._items: dict[str, Session] = {}

    def create(self, username: str, is_owner: bool) -> str:
        now = time.monotonic()
        self._items = {k: s for k, s in self._items.items() if s.expires > now}
        token = secrets.token_urlsafe(32)
        self._items[token] = Session(username, is_owner)
        return token

    def get(self, token: str | None) -> Session | None:
        session = self._items.get(token or "")
        return session if session and session.expires > time.monotonic() else None

    def drop(self, token: str | None) -> None:
        self._items.pop(token or "", None)

    def drop_cashier(self, username: str) -> None:
        self._items = {k: s for k, s in self._items.items() if s.is_owner or s.username != username}


class LoginGuard:
    """Blocks an address after too many wrong passwords."""

    def __init__(self) -> None:
        self._fails: dict[str, list[float]] = {}

    def blocked(self, ip: str) -> bool:
        since = time.monotonic() - FAIL_WINDOW
        self._fails = {k: recent for k, v in self._fails.items() if (recent := [x for x in v if x > since])}
        return len(self._fails.get(ip, [])) >= MAX_FAILS

    def fail(self, ip: str) -> None:
        self._fails.setdefault(ip, []).append(time.monotonic())

    def ok(self, ip: str) -> None:
        self._fails.pop(ip, None)
