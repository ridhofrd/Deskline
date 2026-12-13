"""Live updates for the dashboard: task changes, new steps and the agent's screen.

Events carry only ids and sequence numbers. The dashboard fetches the details through the
authenticated API, so there is a single source of truth and nothing sensitive is broadcast.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Generator
from typing import Any, Protocol

type Event = dict[str, Any]

# A slow viewer must never hold up the worker: each viewer's queue is small and the
# oldest event is dropped when it is full (the dashboard re-fetches state anyway).
QUEUE_SIZE = 64


class FrameSink(Protocol):
    """Where the browser sends screenshots of what the agent is looking at."""

    @property
    def watching(self) -> bool:
        """True when someone has the dashboard open (no viewers, no screenshots)."""
        ...

    def put_frame(self, task_id: int, jpeg: bytes) -> None: ...


class LiveFeed:
    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue[Event]] = set()
        self.frame: bytes | None = None
        self.frame_seq = 0
        self.frame_task: int | None = None

    @property
    def watching(self) -> bool:
        return bool(self._subscribers)

    def publish(self, event: Event) -> None:
        for queue in self._subscribers:
            if queue.full():
                with contextlib.suppress(asyncio.QueueEmpty):
                    queue.get_nowait()
            queue.put_nowait(event)

    @contextlib.contextmanager
    def subscribe(self) -> Generator[asyncio.Queue[Event]]:
        queue: asyncio.Queue[Event] = asyncio.Queue(maxsize=QUEUE_SIZE)
        self._subscribers.add(queue)
        try:
            yield queue
        finally:
            self._subscribers.discard(queue)

    def put_frame(self, task_id: int, jpeg: bytes) -> None:
        self.frame = jpeg
        self.frame_seq += 1
        self.frame_task = task_id
        self.publish({"type": "frame", "seq": self.frame_seq, "task_id": task_id})

    def on_store(self, kind: str, task_id: int) -> None:
        """TaskStore listener: kind is "task" (created or changed), "step" (new log line)
        or "approval" (one was requested or decided)."""
        self.publish({"type": kind, "task_id": task_id})
