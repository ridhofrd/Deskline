"""Runs queued tasks one at a time and reports the outcome.

The executor does the actual work: BrowserExecutor (browser.py) operates a real browser;
PlaceholderExecutor only pretends, for tests and for trying the call flow without a browser.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from typing import Protocol

from deskline.notify import Notifier
from deskline.tasks import Status, Task, TaskStore

log = logging.getLogger(__name__)

type ReportProgress = Callable[[str], Awaitable[None]]


class TaskFailed(Exception):
    """The executor couldn't complete the task. The message is sent to the owner."""


class Executor(Protocol):
    async def run(self, task: Task, report: ReportProgress) -> str:
        """Do the task and return a short result for the owner. Raise to mark it failed."""
        ...

    async def aclose(self) -> None:
        """Release resources (browser, files) on shutdown."""
        ...


class PlaceholderExecutor:
    """Pretends to work, so the end-to-end loop can be tested before the sandbox exists."""

    def __init__(self, step_seconds: float = 2.0) -> None:
        self._step = step_seconds

    async def run(self, task: Task, report: ReportProgress) -> str:
        for note in ("Reading the request", "Planning the steps", "Wrapping up"):
            await report(note)
            await asyncio.sleep(self._step)
        return f"Placeholder run of task {task.id}. I can't operate the computer yet."

    async def aclose(self) -> None:
        return None


class Worker:
    def __init__(
        self,
        store: TaskStore,
        executor: Executor,
        notifier: Notifier,
        *,
        task_timeout: float = 15 * 60,
    ) -> None:
        self._store = store
        self._executor = executor
        self._notifier = notifier
        self._timeout = task_timeout
        self._current: asyncio.Task[str] | None = None
        self._current_id: int | None = None

    async def run_forever(self) -> None:
        requeued = await self._store.requeue_interrupted()
        if requeued:
            log.info("re-queued %d task(s) interrupted by the last shutdown", requeued)
        while True:
            task = await self._store.next_queued()
            if task is None:
                self._store.changed.clear()
                # Re-check after clearing, so a task created in between isn't missed.
                if await self._store.next_queued() is None:
                    await self._store.changed.wait()
                continue
            await self._run_one(task)

    def cancel_current(self, task_id: int) -> None:
        if self._current_id == task_id and self._current and not self._current.done():
            self._current.cancel()

    async def _run_one(self, task: Task) -> None:
        await self._store.update(task.id, status=Status.RUNNING, progress="Starting")

        async def report(note: str) -> None:
            await self._store.update(task.id, progress=note)
            await self._store.add_step(task.id, note)

        self._current_id = task.id
        self._current = asyncio.create_task(self._executor.run(task, report))
        try:
            result = await asyncio.wait_for(self._current, self._timeout)
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise  # the worker itself is shutting down
            await self._notifier.send(f"Task {task.id} cancelled: {task.description}")
            return
        except TimeoutError:
            await self._finish(task, Status.FAILED, "Stopped: took longer than the time limit.")
            return
        except TaskFailed as exc:
            await self._finish(task, Status.FAILED, f"Couldn't finish: {exc}")
            return
        except Exception as exc:
            log.exception("task %d failed", task.id)
            await self._finish(task, Status.FAILED, f"Failed: {type(exc).__name__}")
            return
        finally:
            self._current = None
            self._current_id = None
        await self._finish(task, Status.DONE, result)

    async def _finish(self, task: Task, status: Status, result: str) -> None:
        latest = await self._store.get(task.id)
        if latest is not None and latest.status == Status.CANCELLED:
            return
        await self._store.update(task.id, status=status, result=result, progress="")
        word = "Done" if status == Status.DONE else "Failed"
        await self._notifier.send(f"{word}, task {task.id} ({task.description}): {result}")


async def stop(task: asyncio.Task[None]) -> None:
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
