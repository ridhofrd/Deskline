# pyright: reportPrivateUsage=false
# These test the CLI's private helpers directly; the commands themselves need a terminal.
from __future__ import annotations

import asyncio
import io
import threading
from collections.abc import AsyncIterator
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


def _screen(raw: str) -> str:
    """What a terminal shows after backspaces move the cursor back and spaces overwrite."""
    line: list[str] = []
    col = 0
    for ch in raw:
        if ch == "\b":
            col = max(col - 1, 0)
        else:
            line[col : col + 1] = [ch]
            col += 1
    return "".join(line).rstrip()


class _Terminal(io.StringIO):
    encoding = "utf-8"  # type: ignore[assignment]


async def _slow_reply() -> AsyncIterator[str]:
    await asyncio.sleep(0.25)  # the model thinking
    yield "Hello"
    yield ", "
    await asyncio.sleep(0.25)  # a tool call mid-reply
    yield "there."


async def test_spinner_shows_while_thinking_and_leaves_only_the_reply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli._Spinner, "DELAY", 0.05)
    monkeypatch.setattr(cli._Spinner, "INTERVAL", 0.02)
    out = _Terminal()
    await cli._show_reply(_slow_reply(), out, animate=True)
    raw = out.getvalue()
    assert "thinking..." in raw
    assert any(frame in raw for frame in cli._Spinner.FRAMES)
    assert _screen(raw) == "Hello, there."


async def test_no_spinner_when_output_is_not_a_terminal() -> None:
    out = io.StringIO()
    await cli._show_reply(_slow_reply(), out, animate=False)
    assert out.getvalue() == "Hello, there."


async def test_spinner_falls_back_to_plain_characters() -> None:
    class OldConsole(io.StringIO):
        encoding = "cp1252"  # type: ignore[assignment]

    assert cli._Spinner(OldConsole())._frames == cli._Spinner.PLAIN_FRAMES
