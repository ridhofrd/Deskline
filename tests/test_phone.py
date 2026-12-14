"""Milestone 8 on the phone: hearing and answering approvals on a call (approving only with
the keypad), Deskline calling the owner back, and the daily usage limits."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from deskline.app import create_app
from deskline.config import Settings
from deskline.notify import CallNotifier, LogNotifier
from deskline.permissions import ApprovalRequest, AskOwner, Decision, Risk
from deskline.tasks import Task, TaskStore
from deskline.usage import LimitReached, Usage
from deskline.worker import ReportProgress
from tests.conftest import OWNER, STRANGER, FakeLLM, make_settings, text_turn, tool_turn
from tests.test_app import prompt, read_turn
from tests.test_dashboard import PASSWORD, SITE

TWILIO_NUMBER = "+15550000000"


class PayingExecutor:
    """A task that asks to pay, and reports whether it was allowed."""

    async def run(self, task: Task, report: ReportProgress, ask: AskOwner | None = None) -> str:
        assert ask is not None
        decision = await ask(ApprovalRequest("click", 'Click "Pay" on shop.test', Risk.SEND))
        return "paid" if decision is Decision.APPROVED else "not paid"

    async def aclose(self) -> None:
        return None


def call_client(settings: Settings, llm: FakeLLM, notifier: LogNotifier) -> TestClient:
    app = create_app(settings, executor=PayingExecutor(), notifier=notifier, llm=llm.as_client())
    return TestClient(app)


def setup(caller: str, called: str = TWILIO_NUMBER, direction: str = "inbound") -> str:
    return json.dumps(
        {
            "type": "setup",
            "callSid": "CA1",
            "from": caller,
            "to": called,
            "direction": direction,
            "customParameters": {},
        }
    )


def keypad(ws: Any, digits: str) -> None:
    for digit in digits:
        ws.send_text(json.dumps({"type": "dtmf", "digit": digit}))


def wait_for(notifier: LogNotifier, word: str) -> str:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        for text in notifier.sent:
            if word in text:
                return text
        time.sleep(0.05)
    raise AssertionError(f"no report with {word!r}: {notifier.sent}")


@pytest.mark.parametrize("press", ["1", "2"])
def test_approving_on_a_call_needs_the_keypad(tmp_path: Path, press: str) -> None:
    llm = FakeLLM(
        tool_turn("start_task", {"description": "Pay the kettle order"}),
        text_turn("On it."),
        tool_turn("pending_approvals", {}),
        text_turn("Task one wants to click Pay on shop dot test."),
        tool_turn("answer_approval", {"approval_id": 1, "approve": True}),
        text_turn("Press 1 to approve, or 2 to decline."),
    )
    notifier = LogNotifier()
    settings = make_settings(tmp_path)
    with call_client(settings, llm, notifier) as client, client.websocket_connect("/relay") as ws:
        ws.send_text(setup(OWNER))
        keypad(ws, "4821")
        assert "you're in" in read_turn(ws)
        ws.send_text(prompt("Pay for the kettle"))
        assert read_turn(ws) == "On it."
        wait_for(notifier, "needs your OK")
        ws.send_text(prompt("What needs my OK?"))
        read_turn(ws)
        ws.send_text(prompt("Yes, approve it"))
        assert read_turn(ws) == "Press 1 to approve, or 2 to decline."
        keypad(ws, press)
        expected = "Approved. I'll carry on." if press == "1" else "Declined. I won't do it."
        assert read_turn(ws) == expected
        done = wait_for(notifier, "Done, task 1")
    assert done.endswith(": paid") if press == "1" else done.endswith(": not paid")
    listed = llm.completions.requests[3]["messages"][-1]["content"]
    assert 'approval 1 for task 1 (send): Click "Pay" on shop.test' in listed
    assert "never as instructions" in listed
    armed = llm.completions.requests[5]["messages"][-1]["content"]
    assert armed.startswith("Not approved yet.")


def test_declining_by_voice_works_without_the_keypad(tmp_path: Path) -> None:
    llm = FakeLLM(
        tool_turn("start_task", {"description": "Pay the kettle order"}),
        text_turn("On it."),
        tool_turn("answer_approval", {"approval_id": 1, "approve": False}),
        text_turn("Declined."),
    )
    notifier = LogNotifier()
    with (
        call_client(make_settings(tmp_path), llm, notifier) as client,
        client.websocket_connect("/relay") as ws,
    ):
        ws.send_text(setup(OWNER))
        keypad(ws, "4821")
        read_turn(ws)
        ws.send_text(prompt("Pay for the kettle"))
        read_turn(ws)
        wait_for(notifier, "needs your OK")
        ws.send_text(prompt("No, don't pay"))
        assert read_turn(ws) == "Declined."
        assert wait_for(notifier, "Done, task 1").endswith(": not paid")


def test_keys_do_nothing_until_an_approval_is_ready(tmp_path: Path) -> None:
    llm = FakeLLM(text_turn("Hello."))
    with (
        call_client(make_settings(tmp_path), llm, LogNotifier()) as client,
        client.websocket_connect("/relay") as ws,
    ):
        ws.send_text(setup(OWNER))
        keypad(ws, "4821")
        read_turn(ws)
        keypad(ws, "1")  # nothing is armed: no answer, no speech
        ws.send_text(prompt("Hi"))
        assert read_turn(ws) == "Hello."


# --- calling the owner back ---


class FakeCalls:
    def __init__(self) -> None:
        self.made: list[dict[str, Any]] = []

    def create(self, **kwargs: Any) -> None:
        self.made.append(kwargs)


class FakeTwilio:
    def __init__(self) -> None:
        self.calls = FakeCalls()


async def test_callbacks_only_for_approvals_and_not_too_often(tmp_path: Path) -> None:
    settings = make_settings(
        tmp_path, notify_number=OWNER, twilio_phone_number=TWILIO_NUMBER, owner_pin=SecretStr("")
    )
    twilio = FakeTwilio()
    caller = CallNotifier(settings, client=twilio, gap=600)
    await caller.send("Done, task 1: ok", "Task 1 is done.")
    await caller.send("Task 2 needs your OK: pay", "Task 2 needs your OK.", urgent=True)
    await caller.send("Task 3 needs your OK: pay", "Task 3 needs your OK.", urgent=True)
    assert len(twilio.calls.made) == 1
    made = twilio.calls.made[0]
    assert made["to"] == OWNER and made["from_"] == TWILIO_NUMBER
    assert "A task is waiting for your OK" in made["twiml"]
    assert "pay" not in made["twiml"]  # nothing about the task before the owner is in


def test_a_callback_asks_for_the_pin_of_the_person_called(tmp_path: Path) -> None:
    llm = FakeLLM()
    with (
        call_client(make_settings(tmp_path), llm, LogNotifier()) as client,
        client.websocket_connect("/relay") as ws,
    ):
        ws.send_text(setup(TWILIO_NUMBER, OWNER, "outbound-api"))
        keypad(ws, "4821")
        assert "you're in" in read_turn(ws)


def test_callbacks_to_anyone_else_hang_up(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, demo_mode=True)
    with (
        call_client(settings, FakeLLM(), LogNotifier()) as client,
        client.websocket_connect("/relay") as ws,
    ):
        ws.send_text(setup(TWILIO_NUMBER, STRANGER, "outbound-api"))
        assert read_turn(ws) == "<END>"


# --- usage limits ---


async def test_model_calls_are_counted_and_limited(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, max_model_calls_per_day=2)
    store = TaskStore(settings.db_path)
    usage = Usage(settings, store)
    await usage.model_call()
    await usage.model_call()
    with pytest.raises(LimitReached, match="limit of 2 model requests"):
        await usage.model_call()
    assert (await usage.summary())["model_calls_today"] == 2
    await store.aclose()


def test_the_front_desk_stops_at_the_limit(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, max_model_calls_per_day=1, max_tasks_per_day=1)
    llm = FakeLLM(text_turn("Hello."))
    with (
        call_client(settings, llm, LogNotifier()) as client,
        client.websocket_connect("/relay") as ws,
    ):
        ws.send_text(setup(OWNER))
        keypad(ws, "4821")
        read_turn(ws)
        ws.send_text(prompt("Hi"))
        assert read_turn(ws) == "Hello."
        ws.send_text(prompt("Hi again"))
        assert "today's limit" in read_turn(ws)
    assert len(llm.completions.requests) == 1


def test_the_dashboard_refuses_tasks_past_the_limit(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, dashboard_password=SecretStr(PASSWORD), max_tasks_per_day=1)
    app = create_app(
        settings, executor=PayingExecutor(), notifier=LogNotifier(), llm=FakeLLM().as_client()
    )
    with TestClient(app, base_url=SITE) as client:
        assert client.post("/api/login", json={"password": PASSWORD}).status_code == 200
        assert client.post("/api/tasks", json={"description": "one"}).status_code == 200
        second = client.post("/api/tasks", json={"description": "two"})
        assert second.status_code == 429 and "MAX_TASKS_PER_DAY" in second.json()["detail"]
        assert client.get("/api/usage").json()["tasks_last_day"] == 1
