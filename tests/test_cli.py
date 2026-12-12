# pyright: reportPrivateUsage=false
# These test the CLI's private helpers directly; the commands themselves need a terminal.
from __future__ import annotations

import asyncio
import threading
from typing import Any

import pytest

from deskline import cli


async def test_prompt_reads_on_a_daemon_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    # A normal thread stuck in input() kept Ctrl+C from exiting until Enter was pressed.
    seen: list[threading.Thread] = []

    def fake_input(prompt: str) -> str:
        seen.append(threading.current_thread())
        return "  hello  "

    monkeypatch.setattr("builtins.input", fake_input)
    assert await cli._ask("you> ") == "  hello  "
    assert seen and seen[0].daemon


async def test_prompt_passes_on_end_of_input(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_more_input(prompt: str) -> str:
        raise EOFError

    monkeypatch.setattr("builtins.input", no_more_input)
    with pytest.raises(EOFError):
        await cli._ask("you> ")


def test_ctrl_c_exits_quietly_with_130() -> None:
    async def interrupted() -> int:
        raise KeyboardInterrupt

    async def finished() -> int:
        await asyncio.sleep(0)
        return 0

    assert cli._run(interrupted()) == 130
    assert cli._run(finished()) == 0


def test_only_the_stopped_driver_error_is_hidden() -> None:
    reported: list[dict[str, Any]] = []

    class Loop:
        def default_exception_handler(self, context: dict[str, Any]) -> None:
            reported.append(context)

    loop: Any = Loop()
    cli._hide_driver_exit(loop, {"exception": Exception(cli._DRIVER_GONE)})
    assert reported == []
    other = {"exception": RuntimeError("something else")}
    cli._hide_driver_exit(loop, other)
    assert reported == [other]
