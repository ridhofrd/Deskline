"""Use Deskline from the terminal, without a phone call (no Twilio credit needed).

uv run deskline-chat                 talk to the front desk by typing
uv run deskline-task "find ..."      run one task in the browser and watch it
"""

from __future__ import annotations

import argparse
import asyncio
import io
import logging
import sys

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
            text = (await asyncio.to_thread(input, "you> ")).strip()
            if text.lower() in {"quit", "exit"}:
                break
            if not text:
                continue
            print("agent> ", end="", flush=True)
            async for token in desk.reply(text):
                print(token, end="", flush=True)
            print("\n")
    except (KeyboardInterrupt, EOFError):
        pass
    finally:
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


def main() -> None:
    _safe_console()
    logging.basicConfig(level=logging.WARNING)
    asyncio.run(_chat())


def main_task() -> None:
    parser = argparse.ArgumentParser(
        prog="deskline-task", description="Run one task in the browser."
    )
    parser.add_argument("description", nargs="+", help="what to do, in plain words")
    args = parser.parse_args()
    _safe_console()
    logging.basicConfig(level=logging.WARNING)
    sys.exit(asyncio.run(_task(" ".join(args.description))))


if __name__ == "__main__":
    main()
