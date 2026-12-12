"""Use Deskline from the terminal, without a phone call (no Twilio credit needed).

uv run deskline-chat                 talk to the front desk by typing
uv run deskline-task "find ..."      run one task in the browser and watch it
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import io
import logging
import sys
import threading
from collections.abc import Coroutine
from typing import Any

from deskline.browser import make_executor
from deskline.config import get_settings
from deskline.frontdesk import FrontDesk, make_llm
from deskline.tasks import Status, TaskStore
from deskline.worker import TaskFailed, Worker, stop


class _EchoStore(TaskStore):
    """Prints each step of the worker's action log as it happens."""

    async def add_step(self, task_id: int, note: str) -> None:
        await super().add_step(task_id, note)
        print(f"\n  [task {task_id}] {note}", flush=True)


class _PrintNotifier:
    async def send(self, text: str) -> None:
        print(f"\n[sms] {text}\n", flush=True)


async def _ask(prompt: str) -> str:
    """input() on a daemon thread.

    asyncio.to_thread would use a normal thread, and Python waits for those before it exits,
    so Ctrl+C at the prompt hung until someone pressed Enter. A daemon thread is left behind.
    """
    loop = asyncio.get_running_loop()
    answer: asyncio.Future[str] = loop.create_future()

    def settle(text: str | None, error: BaseException | None) -> None:
        if answer.done():
            return
        if error is not None:
            answer.set_exception(error)
        else:
            answer.set_result(text or "")

    def read() -> None:
        try:
            text, error = input(prompt), None
        except BaseException as exc:  # EOFError, or KeyboardInterrupt on some consoles
            text, error = None, exc
        with contextlib.suppress(RuntimeError):  # the loop already closed: we are exiting
            loop.call_soon_threadsafe(settle, text, error)

    threading.Thread(target=read, name="deskline-input", daemon=True).start()
    return await answer


async def _chat() -> None:
    settings = get_settings()
    store = _EchoStore(settings.db_path)
    llm = make_llm(settings)
    executor = make_executor(settings, llm)
    worker = Worker(store, executor, _PrintNotifier())
    worker_task = asyncio.create_task(worker.run_forever())
    desk = FrontDesk(
        settings=settings,
        store=store,
        llm=llm,
        caller="cli",
        owner=True,
        cancel_running=worker.cancel_current,
    )
    print(f"Talking to {settings.agent_name} ({settings.llm_model}). Ctrl+C or 'quit' to exit.\n")
    try:
        while True:
            text = (await _ask("you> ")).strip()
            if text.lower() in {"quit", "exit"}:
                break
            if not text:
                continue
            print("agent> ", end="", flush=True)
            async for token in desk.reply(text):
                print(token, end="", flush=True)
            print("\n")
    except (KeyboardInterrupt, EOFError, asyncio.CancelledError):
        pass  # Ctrl+C or Ctrl+D/Ctrl+Z: leave quietly
    finally:
        print("\nBye.", flush=True)
        await stop(worker_task)
        await executor.aclose()
        store.close()


async def _task(description: str) -> int:
    settings = get_settings()
    store = TaskStore(settings.db_path)
    executor = make_executor(settings, make_llm(settings))
    task = await store.create(description, caller="cli")
    print(f"Task {task.id}: {description}")
    print(f"Model {settings.llm_model}, up to {settings.worker_max_steps} steps.\n")

    async def report(note: str) -> None:
        await store.add_step(task.id, note)
        print(f"  - {note}", flush=True)

    await store.update(task.id, status=Status.RUNNING)
    try:
        result = await executor.run(task, report)
    except TaskFailed as exc:
        await store.update(task.id, status=Status.FAILED, result=str(exc))
        print(f"\nCouldn't finish: {exc}")
        return 1
    except (KeyboardInterrupt, asyncio.CancelledError):
        await store.update(task.id, status=Status.CANCELLED)
        print("\nCancelled.")
        return 130
    else:
        await store.update(task.id, status=Status.DONE, result=result)
        print(f"\nDone: {result}")
        return 0
    finally:
        await executor.aclose()
        store.close()


def _safe_console() -> None:
    """Never crash on a character the console can't show (e.g. Windows cp1252 pipes)."""
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(errors="replace")


_DRIVER_GONE = "Connection closed while reading from the driver"


def _hide_driver_exit(loop: asyncio.AbstractEventLoop, context: dict[str, Any]) -> None:
    # On Windows, Ctrl+C also stops Playwright's driver process, and Playwright leaves an
    # unread error about it behind. That is expected on exit; report everything else.
    if _DRIVER_GONE in str(context.get("exception", "")):
        return
    loop.default_exception_handler(context)


def _run(main: Coroutine[Any, Any, int | None]) -> int:
    """asyncio.run, but Ctrl+C ends quietly with exit code 130 instead of a traceback."""
    try:
        with asyncio.Runner() as runner:
            runner.get_loop().set_exception_handler(_hide_driver_exit)
            return runner.run(main) or 0
    except KeyboardInterrupt:
        return 130


def main() -> None:
    _safe_console()
    logging.basicConfig(level=logging.WARNING)
    _run(_chat())


def main_task() -> None:
    parser = argparse.ArgumentParser(
        prog="deskline-task", description="Run one task in the browser."
    )
    parser.add_argument("description", nargs="+", help="what to do, in plain words")
    args = parser.parse_args()
    _safe_console()
    logging.basicConfig(level=logging.WARNING)
    sys.exit(_run(_task(" ".join(args.description))))


if __name__ == "__main__":
    main()
