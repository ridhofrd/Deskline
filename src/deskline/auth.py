"""Login for the web dashboard.

The dashboard can watch and stop the agent, so it is treated like the phone line: off unless
a long password is set, with a signed session cookie and a lockout after repeated failures.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import logging
import os
import secrets
import time
from collections import deque
from enum import Enum
from pathlib import Path

from deskline.config import Settings

log = logging.getLogger(__name__)

SESSION_COOKIE = "deskline_session"
SESSION_SECONDS = 7 * 24 * 3600
MIN_PASSWORD_LENGTH = 12
# At most this many wrong passwords per window, from anywhere. It's counted globally
# because behind a tunnel every visitor shares the tunnel's address.
MAX_FAILURES = 10
FAILURE_WINDOW = 15 * 60


class Login(Enum):
    OK = "ok"
    WRONG = "wrong"
    LOCKED = "locked"


def _digest(text: str) -> bytes:
    return hashlib.sha256(text.encode()).digest()


def _load_or_create_key(path: Path) -> bytes:
    if path.exists():
        return path.read_bytes()
    path.parent.mkdir(parents=True, exist_ok=True)
    key = secrets.token_bytes(32)
    path.write_bytes(key)
    with contextlib.suppress(OSError):  # no POSIX permissions on Windows
        os.chmod(path, 0o600)
    return key


class DashboardAuth:
    def __init__(self, settings: Settings) -> None:
        password = settings.dashboard_password.get_secret_value()
        self.enabled = len(password) >= MIN_PASSWORD_LENGTH
        if password and not self.enabled:
            log.error(
                "DASHBOARD_PASSWORD is shorter than %d characters; the dashboard stays off",
                MIN_PASSWORD_LENGTH,
            )
        self._password = _digest(password)
        # Sessions are signed with a random key kept in the data folder, mixed with the
        # password, so changing the password logs every session out.
        secret = _load_or_create_key(settings.data_dir / "session.key") if self.enabled else b""
        self._key = hmac.new(secret, password.encode(), hashlib.sha256).digest()
        self._failures: deque[float] = deque()

    def login(self, password: str, now: float | None = None) -> Login:
        now = time.time() if now is None else now
        while self._failures and self._failures[0] < now - FAILURE_WINDOW:
            self._failures.popleft()
        if not self.enabled or len(self._failures) >= MAX_FAILURES:
            return Login.LOCKED
        if hmac.compare_digest(_digest(password), self._password):
            return Login.OK
        self._failures.append(now)
        log.warning("wrong dashboard password (%d recent failures)", len(self._failures))
        return Login.WRONG

    def issue(self, now: float | None = None) -> str:
        expires = int((time.time() if now is None else now) + SESSION_SECONDS)
        payload = f"{expires}.{secrets.token_urlsafe(12)}"
        return f"{payload}.{self._sign(payload)}"

    def session_is_valid(self, token: str | None, now: float | None = None) -> bool:
        if not self.enabled or not token:
            return False
        payload, _, signature = token.rpartition(".")
        if not payload or not hmac.compare_digest(signature, self._sign(payload)):
            return False
        expires, _, _ = payload.partition(".")
        try:
            return int(expires) > (time.time() if now is None else now)
        except ValueError:
            return False

    def _sign(self, payload: str) -> str:
        return hmac.new(self._key, payload.encode(), hashlib.sha256).hexdigest()
