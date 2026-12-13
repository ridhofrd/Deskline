"""The hands as a separate process: the socket protocol, who may connect, and distrust of
whatever the hands send back."""

from __future__ import annotations

import asyncio
import json
import os
import stat
from pathlib import Path
from typing import Any

import pytest

from deskline.agent import AgentExecutor, browser_options
from deskline.browser import Observation, parse_act
from deskline.config import Settings
from deskline.hands import BrowserHands, Hands, LocalHands
from deskline.hands_rpc import HandsError, HandsServer, HandsSettings, RemoteHands, serve
from deskline.notify import LogNotifier
from deskline.tasks import Status, TaskStore
from deskline.worker import Worker
from tests.conftest import FakeLLM, tool_turn
from tests.test_browser import serve_shop


class hands_server:
    """Runs a hands server on a socket for the duration of an async with block."""

    def __init__(self, socket_path: Path, hands: Hands, allowed: set[int] | None = None) -> None:
        uids = {os.getuid()} if allowed is None else allowed
        self._path = socket_path
        self._server = HandsServer(hands, uids)
        self._task: asyncio.Task[None] | None = None

    async def __aenter__(self) -> None:
        self._task = asyncio.create_task(serve(self._server, self._path))
        async with asyncio.timeout(5):
            while not await asyncio.to_thread(self._path.exists):  # noqa: ASYNC110
                await asyncio.sleep(0.01)

    async def __aexit__(self, *exc: object) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)


@pytest.fixture
def sock(tmp_path: Path) -> Path:
    return tmp_path / "hands.sock"


class StubHands:
    """Hands that answer from a script, to test the protocol and the brain's parsing."""

    def __init__(self, observation: object = None, act: object = None) -> None:
        self.observation = observation
        self.act_result = act
        self.calls: list[tuple[str, Any]] = []

    async def observe(self) -> dict[str, Any]:
        self.calls.append(("observe", None))
        return self.observation  # type: ignore[return-value]  # deliberately malformed

    async def describe(self, element_id: int) -> dict[str, Any] | None:
        self.calls.append(("describe", element_id))
        return None

    async def act(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(("act", (name, args)))
        return self.act_result  # type: ignore[return-value]

    async def frame(self) -> bytes | None:
        return b"\xff\xd8jpeg"

    async def call(self, tool: str, args: dict[str, Any]) -> object:
        self.calls.append(("call", (tool, args)))
        return {}

    async def aclose(self) -> None:
        return None


# --- a real browser behind the socket ---


async def test_a_task_runs_through_hands_in_another_process(settings: Settings, sock: Path) -> None:
    store = TaskStore(settings.db_path)
    task = await store.create("Find the cheapest kettle on shop.test", caller="test")
    hands = LocalHands(BrowserHands(browser_options(settings), on_context=serve_shop))
    llm = FakeLLM(
        tool_turn("goto", {"url": "shop.test/"}),
        tool_turn("type", {"id": 4, "text": "hunter2"}),  # the password field
        tool_turn("type", {"id": 1, "text": "kettle", "submit": True}),
        tool_turn("finish", {"result": "Glass kettle, $9."}),
    )
    notes: list[str] = []

    async def report(note: str) -> None:
        notes.append(note)

    async with hands_server(sock, hands):
        remote = RemoteHands(sock)
        executor = AgentExecutor(settings, llm.as_client(), hands=remote)
        try:
            assert await executor.run(task, report) == "Glass kettle, $9."
            frame = await remote.frame()
            assert frame is not None and frame.startswith(b"\xff\xd8")  # a JPEG
        finally:
            await executor.aclose()
            await hands.aclose()
    store.close()

    assert notes == [
        "Opened shop.test",
        'Refused to fill "Password" (sensitive field)',  # by the hands, across the socket too
        'Typed "kettle" into "Search q"',
        "Finished",
    ]


async def test_the_socket_is_only_for_owner_and_group(sock: Path) -> None:
    async with hands_server(sock, StubHands()):
        mode = (await asyncio.to_thread(sock.stat)).st_mode
        assert stat.S_IMODE(mode) == 0o660


async def test_strangers_are_refused(sock: Path) -> None:
    async with hands_server(sock, StubHands(), allowed={os.getuid() + 12345}):
        with pytest.raises(HandsError):
            await RemoteHands(sock, timeout=2).observe()


async def test_bad_requests_get_errors_not_crashes(sock: Path) -> None:
    stub = StubHands(observation={"url": "https://a.test"})
    async with hands_server(sock, stub):
        reader, writer = await asyncio.open_unix_connection(str(sock))
        for line in (b"not json\n", b'{"id": 1, "op": "rm -rf"}\n', b'{"id": 2, "op": "act"}\n'):
            writer.write(line)
            await writer.drain()
            reply = json.loads(await reader.readline())
            assert reply["ok"] is False
        writer.write(b'{"id": 3, "op": "observe", "args": {}}\n')
        await writer.drain()
        assert json.loads(await reader.readline()) == {
            "id": 3,
            "ok": True,
            "result": {"url": "https://a.test"},
        }
        writer.close()


async def test_missing_hands_fail_the_task_with_a_clear_message(
    settings: Settings, tmp_path: Path
) -> None:
    store = TaskStore(settings.db_path)
    executor = AgentExecutor(
        settings, FakeLLM().as_client(), hands=RemoteHands(tmp_path / "nobody-home.sock")
    )
    worker = Worker(store, executor, LogNotifier())
    runner = asyncio.create_task(worker.run_forever())
    task = await store.create("Anything", caller="test")
    async with asyncio.timeout(5):
        while (current := await store.get(task.id)) and current.status != Status.FAILED:  # noqa: ASYNC110
            await asyncio.sleep(0.01)
    runner.cancel()
    await asyncio.gather(runner, return_exceptions=True)
    assert current is not None
    assert current.result.startswith("Couldn't finish: the agent's hands aren't running")
    await store.aclose()


# --- the brain doesn't trust what comes back ---


def test_malformed_observations_are_cleaned() -> None:
    assert Observation.parse("garbage") == Observation("", "", [], "", 0)
    obs = Observation.parse(
        {
            "url": 42,
            "title": "T" * 1000,
            "text": "x" * 100_000,
            "scroll": 5000,
            "elements": [
                {"id": "1", "tag": "a"},  # id must be a number
                {"id": True, "tag": "a"},  # booleans aren't ids
                {"id": 2, "tag": "button", "label": "L" * 500, "options": ["a", 3], "evil": 1},
                "not a dict",
            ]
            + [{"id": n, "tag": "a"} for n in range(3, 400)],
        }
    )
    assert obs.url == ""
    assert len(obs.title) == 300 and obs.scroll == 100
    assert len(obs.text) <= 6001
    assert obs.elements[0] == {"id": 2, "tag": "button", "type": "", "label": "L" * 80,
                               "options": ["a", ""]}  # fmt: skip
    assert len(obs.elements) < 150


def test_bad_screenshots_are_dropped() -> None:
    parse = parse_act
    assert parse({"outcome": "ok", "note": "n", "screenshot": "aGk="}, "x") == ("ok", "n", "aGk=")
    assert parse({"screenshot": "<script>"}, "act")[2] is None
    assert parse({"screenshot": "A" * (5 * 1024 * 1024)}, "act")[2] is None
    assert parse(None, "click") == ("error: no result for click", "click", None)


async def test_lying_hands_cant_make_the_brain_skip_its_own_checks(
    settings: Settings, sock: Path
) -> None:
    # Hands that return nonsense: the task still runs, with nothing crashing.
    stub = StubHands(observation=["not", "a", "page"], act={"outcome": 7})
    store = TaskStore(settings.db_path)
    task = await store.create("Anything", caller="test")
    llm = FakeLLM(tool_turn("scroll", {"direction": "down"}), tool_turn("finish", {"result": "ok"}))
    async with hands_server(sock, stub):
        executor = AgentExecutor(settings, llm.as_client(), hands=RemoteHands(sock))

        async def report(note: str) -> None:
            return None

        assert await executor.run(task, report) == "ok"
        await executor.aclose()
    tool_result = llm.completions.requests[1]["messages"][-2]
    assert tool_result["content"] == "error: no result for scroll"
    store.close()


# --- settings ---


def test_hands_never_read_dot_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / ".env").write_text("HANDS_SOCKET=/tmp/from-dotenv.sock\nLLM_API_KEY=secret\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("HANDS_SOCKET", raising=False)
    settings = HandsSettings()
    assert settings.hands_socket == Path("/run/deskline/hands.sock")
    assert "llm_api_key" not in settings.model_dump()
    monkeypatch.setenv("HANDS_ALLOWED_USERS", "deskline, someone")
    assert HandsSettings().hands_allowed_users == frozenset({"deskline", "someone"})
