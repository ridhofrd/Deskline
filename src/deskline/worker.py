"""Runs queued tasks one at a time and reports the outcome.

The executor does the actual work: AgentExecutor (agent.py) runs the agent with its apps;
PlaceholderExecutor only pretends, for tests and for trying the call flow without a browser.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol

from deskline.notify import Notifier
from deskline.permissions import ApprovalRequest, AskOwner, Decision
from deskline.takeover import TakeOver
from deskline.tasks import Status, Task, TaskStore

log = logging.getLogger(__name__)

type ReportProgress = Callable[[str], Awaitable[None]]


class TaskFailed(Exception):
    """The executor couldn't complete the task. The message is sent to the owner."""


@dataclass(frozen=True, slots=True)
class TaskOutcome:
    """A finished task's result, when there's more to tell than the text."""

    result: str
    files_ready: int = 0  # files put in to-phone for the owner


class Executor(Protocol):
    async def run(
        self, task: Task, report: ReportProgress, ask: AskOwner | None = None
    ) -> str | TaskOutcome:
        """Do the task and return a short result for the owner. Raise to mark it failed.

        Before a risky action, call ask() and wait for the owner's decision. Without ask
        (tests, the command line), risky actions are declined.
        """
        ...

    async def aclose(self) -> None:
        """Release resources (browser, files) on shutdown."""
        ...


class PlaceholderExecutor:
    """Pretends to work, so the end-to-end loop can be tested before the sandbox exists."""

    def __init__(self, step_seconds: float = 2.0) -> None:
        self._step = step_seconds

    async def run(self, task: Task, report: ReportProgress, ask: AskOwner | None = None) -> str:
        for note in ("Reading the request", "Planning the steps", "Wrapping up"):
            await report(note)
            await asyncio.sleep(self._step)
        return f"Placeholder run of task {task.id}. I can't operate the computer yet."

    async def aclose(self) -> None:
        return None


class Worker:
    """Takes queued tasks one at a time and runs them with the executor.

    The time limit counts only time spent working: while a task waits for the owner's
    approval, its clock is paused.
    """

    def __init__(
        self,
        store: TaskStore,
        executor: Executor,
        notifier: Notifier,
        *,
        task_timeout: float = 15 * 60,
        approval_timeout: float = 10 * 60,
        takeover: TakeOver | None = None,
    ) -> None:
        self._store = store
        self._executor = executor
        self._notifier = notifier
        self._timeout = task_timeout
        self._approval_timeout = approval_timeout
        self._takeover = takeover
        self._waited_base = 0.0
        self._current: asyncio.Task[str | TaskOutcome] | None = None
        self._current_id: int | None = None
        self._timed_out = False
        # Time accounting for the current task's limit.
        self._started = 0.0
        self._paused_total = 0.0
        self._paused_since: float | None = None
        # Approval id -> the future its waiting task is blocked on.
        self._waiting: dict[int, asyncio.Future[Decision]] = {}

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

    async def decide(self, approval_id: int, approve: bool) -> bool:
        """The owner's answer to an approval. False if it was no longer pending."""
        decision = Decision.APPROVED if approve else Decision.DENIED
        approval = await self._store.decide(approval_id, decision)
        if approval is None:
            return False
        waiter = self._waiting.get(approval_id)
        if waiter is not None and not waiter.done():
            waiter.set_result(decision)
        return True

    # --- one task ---

    def _active_seconds(self) -> float:
        now = time.monotonic()
        paused = self._paused_total
        if self._paused_since is not None:
            paused += now - self._paused_since
        if self._takeover is not None:
            paused += self._takeover.waited_seconds() - self._waited_base
        return now - self._started - paused

    def _owner_has_it(self) -> bool:
        return self._paused_since is not None or (
            self._takeover is not None and self._takeover.waiting
        )

    @property
    def current_id(self) -> int | None:
        """The task running now, if any."""
        return self._current_id

    async def _watchdog(self, job: asyncio.Task[str | TaskOutcome]) -> None:
        """Cancel the job once it has worked longer than the limit, not counting pauses."""
        while not job.done():
            remaining = self._timeout - self._active_seconds()
            if remaining <= 0 and not self._owner_has_it():
                self._timed_out = True
                job.cancel()
                return
            if self._owner_has_it():
                await asyncio.sleep(0.25)  # waiting for the owner: the clock is stopped
            else:
                await asyncio.sleep(max(min(remaining, 1.0), 0.01))

    async def _run_one(self, task: Task) -> None:
        await self._store.update(task.id, status=Status.RUNNING, progress="Starting")

        async def report(note: str) -> None:
            await self._store.update(task.id, progress=note)
            await self._store.add_step(task.id, note)

        async def ask(request: ApprovalRequest) -> Decision:
            return await self._ask_owner(task, request)

        self._current_id = task.id
        self._timed_out = False
        self._started = time.monotonic()
        self._paused_total = 0.0
        self._paused_since = None
        self._waited_base = self._takeover.waited_seconds() if self._takeover else 0.0
        self._current = asyncio.create_task(self._executor.run(task, report, ask))
        watchdog = asyncio.create_task(self._watchdog(self._current))
        try:
            result = await self._current
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise  # the worker itself is shutting down
            if self._timed_out:
                await self._finish(task, Status.FAILED, "Stopped: took longer than the time limit.")
                return
            await self._notifier.send(f"Task {task.id} cancelled: {task.description}")
            return
        except TaskFailed as exc:
            await self._finish(task, Status.FAILED, f"Couldn't finish: {exc}")
            return
        except Exception as exc:
            log.exception("task %d failed", task.id)
            await self._finish(task, Status.FAILED, f"Failed: {type(exc).__name__}")
            return
        finally:
            watchdog.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watchdog
            self._current = None
            self._current_id = None
        outcome = result if isinstance(result, TaskOutcome) else TaskOutcome(result)
        await self._finish(task, Status.DONE, outcome.result, files_ready=outcome.files_ready)

    async def _ask_owner(self, task: Task, request: ApprovalRequest) -> Decision:
        approval = await self._store.request_approval(
            task.id, request.action, request.summary, request.risk
        )
        waiter: asyncio.Future[Decision] = asyncio.get_running_loop().create_future()
        self._waiting[approval.id] = waiter
        await self._store.update(task.id, status=Status.WAITING, progress="Waiting for your OK")
        await self._store.add_step(task.id, f"Asked for approval: {request.summary}")
        await self._notifier.send(
            f"Task {task.id} needs your OK: {request.summary}. "
            "Approve or decline it on the dashboard.",
            f"Task {task.id} needs your OK. Open the dashboard to answer.",
            urgent=True,
        )
        paused_from = self._paused_since = time.monotonic()
        try:
            decision = await asyncio.wait_for(waiter, self._approval_timeout)
        except TimeoutError:
            # Record it, unless the owner answered at the very last moment.
            late = await self._store.decide(approval.id, Decision.EXPIRED)
            decision = Decision.EXPIRED if late is not None else await self._decided(approval.id)
        except asyncio.CancelledError:
            await self._store.decide(approval.id, Decision.EXPIRED)
            raise
        finally:
            self._waiting.pop(approval.id, None)
            self._paused_total += time.monotonic() - paused_from
            self._paused_since = None
        words = {
            Decision.APPROVED: "Approved",
            Decision.DENIED: "Declined",
            Decision.EXPIRED: "No answer in time, declined",
        }
        await self._store.add_step(task.id, f"{words[decision]}: {request.summary}")
        latest = await self._store.get(task.id)
        if latest is not None and latest.status == Status.WAITING:
            await self._store.update(task.id, status=Status.RUNNING, progress=words[decision])
        return decision

    async def _decided(self, approval_id: int) -> Decision:
        approval = await self._store.get_approval(approval_id)
        if approval is None or approval.status not in tuple(Decision):
            return Decision.EXPIRED
        return Decision(approval.status)

    async def _finish(
        self, task: Task, status: Status, result: str, *, files_ready: int = 0
    ) -> None:
        latest = await self._store.get(task.id)
        if latest is not None and latest.status == Status.CANCELLED:
            return
        await self._store.update(task.id, status=status, result=result, progress="")
        word = "Done" if status == Status.DONE else "Failed"
        notice = f"Task {task.id} is done." if status == Status.DONE else f"Task {task.id} failed."
        if files_ready:
            files = f"{files_ready} files are" if files_ready > 1 else "1 file is"
            notice += f" {files} ready to download."
        await self._notifier.send(f"{word}, task {task.id} ({task.description}): {result}", notice)


async def stop(task: asyncio.Task[None]) -> None:
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
