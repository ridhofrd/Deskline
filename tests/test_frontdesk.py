from __future__ import annotations

from collections.abc import AsyncIterator

import pytest

from deskline.config import Settings
from deskline.frontdesk import FALLBACK_REPLY, FrontDesk
from deskline.tasks import Status, TaskStore
from tests.conftest import FakeLLM, text_turn, tool_turn


@pytest.fixture
async def store(settings: Settings) -> AsyncIterator[TaskStore]:
    s = TaskStore(settings.db_path)
    yield s
    s.close()


async def say(desk: FrontDesk, text: str) -> str:
    return "".join([t async for t in desk.reply(text)])


async def test_cancel_tool(settings: Settings, store: TaskStore) -> None:
    task = await store.create("book a table", caller="x")
    cancelled: list[int] = []
    llm = FakeLLM(tool_turn("cancel_task", {"task_id": task.id}), text_turn("Cancelled."))
    desk = FrontDesk(
        settings=settings,
        store=store,
        llm=llm.as_client(),
        caller="x",
        owner=True,
        cancel_running=cancelled.append,
    )
    assert await say(desk, "cancel that") == "Cancelled."
    after = await store.get(task.id)
    assert after is not None and after.status is Status.CANCELLED
    assert cancelled == [task.id]


async def test_bad_tool_arguments_do_not_crash(settings: Settings, store: TaskStore) -> None:
    llm = FakeLLM(tool_turn("cancel_task", {"task_id": "abc"}), text_turn("Which task?"))
    desk = FrontDesk(settings=settings, store=store, llm=llm.as_client(), caller="x", owner=True)
    assert await say(desk, "cancel it") == "Which task?"
    assert desk.messages[-2]["role"] == "tool"
    assert str(desk.messages[-2].get("content", "")).startswith("error")


async def test_text_around_a_tool_call_is_spaced(settings: Settings, store: TaskStore) -> None:
    llm = FakeLLM(
        [{"content": "Let me check."}, *tool_turn("task_status", {})],
        text_turn("No tasks yet."),
    )
    desk = FrontDesk(settings=settings, store=store, llm=llm.as_client(), caller="x", owner=True)
    assert await say(desk, "anything running?") == "Let me check. No tasks yet."


async def test_empty_reply_is_never_silent(settings: Settings, store: TaskStore) -> None:
    # A reasoning model that spends its whole budget thinking returns no text at all.
    llm = FakeLLM([{"content": ""}])
    desk = FrontDesk(settings=settings, store=store, llm=llm.as_client(), caller="x", owner=True)
    assert await say(desk, "what do you see?") == FALLBACK_REPLY
    assert desk.messages[-1] == {"role": "assistant", "content": FALLBACK_REPLY}


async def test_interrupt_keeps_only_what_was_heard(settings: Settings, store: TaskStore) -> None:
    llm = FakeLLM(text_turn("Sure, I can look up flights, hotels and trains for you."))
    desk = FrontDesk(settings=settings, store=store, llm=llm.as_client(), caller="x", owner=True)
    await say(desk, "what can you do")
    desk.interrupted("Sure, I can look up flights")
    assert desk.messages[-1] == {
        "role": "assistant",
        "content": "Sure, I can look up flights [interrupted by caller]",
    }


async def test_thinking_is_off_by_default_and_reasoning_is_kept(
    settings: Settings, store: TaskStore
) -> None:
    llm = FakeLLM(
        [{"reasoning_content": "They want a status."}, *tool_turn("task_status", {})],
        text_turn("Nothing is running."),
    )
    desk = FrontDesk(settings=settings, store=store, llm=llm.as_client(), caller="x", owner=True)
    assert await say(desk, "anything running?") == "Nothing is running."
    assert llm.completions.requests[0]["extra_body"] == {"thinking": {"type": "disabled"}}
    # If thinking is ever on, DeepSeek requires earlier reasoning to be sent back with tools.
    tool_turn_msg = llm.completions.requests[1]["messages"][-2]
    assert tool_turn_msg.get("reasoning_content") == "They want a status."
