"""Take-over: the owner takes control of one of the agent's apps, and gives it back.

While the owner holds an app, the agent waits before its next action in that app (and that
waiting doesn't count against the task's time limit). Only one controller at a time: the
owner or the agent. If the owner forgets to hand back, control returns to the agent after
IDLE_LIMIT seconds without any typing.
"""

from __future__ import annotations

import asyncio
import time

IDLE_LIMIT = 10 * 60


class TakeOver:
    def __init__(self, idle_limit: float = IDLE_LIMIT) -> None:
        self._idle_limit = idle_limit
        self._last_used: dict[str, float] = {}  # app -> when the owner last did something
        self._changed = asyncio.Event()
        # How long the agent has spent waiting for the owner, for the worker's clock.
        self._waited = 0.0
        self._waiting_since: float | None = None

    def held(self, app: str) -> bool:
        last = self._last_used.get(app)
        if last is None:
            return False
        if time.monotonic() - last > self._idle_limit:
            self.give(app)
            return False
        return True

    def take(self, app: str) -> None:
        self._last_used[app] = time.monotonic()
        self._wake()

    def touch(self, app: str) -> None:
        if app in self._last_used:
            self._last_used[app] = time.monotonic()

    def give(self, app: str) -> bool:
        """Hand back. False if the owner didn't hold it."""
        if self._last_used.pop(app, None) is None:
            return False
        self._wake()
        return True

    def _wake(self) -> None:
        self._changed.set()
        self._changed = asyncio.Event()

    async def wait_free(self, app: str) -> None:
        """Wait until the owner hands the app back (or the idle limit gives it back)."""
        if not self.held(app):
            return
        started = self._waiting_since = time.monotonic()
        try:
            while self.held(app):
                changed = self._changed
                try:
                    await asyncio.wait_for(changed.wait(), 1.0)
                except TimeoutError:
                    pass
        finally:
            self._waited += time.monotonic() - started
            self._waiting_since = None

    @property
    def waiting(self) -> bool:
        return self._waiting_since is not None

    def waited_seconds(self) -> float:
        """All the time the agent has spent waiting for the owner so far."""
        now = time.monotonic()
        current = now - self._waiting_since if self._waiting_since is not None else 0.0
        return self._waited + current
