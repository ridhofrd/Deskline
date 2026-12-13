"""End-to-end tests of the gateway: TwiML webhook and the Conversation Relay WebSocket."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from starlette.testclient import WebSocketTestSession

from deskline.app import create_app
from deskline.config import Settings
from deskline.notify import LogNotifier
from deskline.worker import PlaceholderExecutor
from tests.conftest import (
    OWNER,
    STRANGER,
    FakeLLM,
    make_settings,
    sign,
    text_turn,
    tool_turn,
)


def client_for(settings: Settings, llm: FakeLLM, notifier: LogNotifier | None = None) -> TestClient:
    app = create_app(
        settings,
        executor=PlaceholderExecutor(step_seconds=0),
        notifier=notifier or LogNotifier(),
        llm=llm.as_client(),
    )
    return TestClient(app)


def setup_msg(caller: str) -> str:
    return json.dumps(
        {
            "type": "setup",
            "sessionId": "VX1",
            "callSid": "CA1",
            "from": caller,
            "to": "+15550000000",
            "direction": "inbound",
            "customParameters": {},
        }
    )


def prompt(text: str) -> str:
    return json.dumps({"type": "prompt", "voicePrompt": text, "lang": "en-US", "last": True})


def read_turn(ws: WebSocketTestSession) -> str:
    """Collect text tokens until Twilio would consider the turn finished."""
    spoken: list[str] = []
    while True:
        msg: dict[str, Any] = ws.receive_json()
        if msg["type"] == "end":
            return "<END>"
        spoken.append(msg["token"])
        if msg["last"]:
            return "".join(spoken)


# --- /twiml ---


def test_twiml_rejects_strangers(settings: Settings) -> None:
    with client_for(settings, FakeLLM()) as client:
        r = client.post("/twiml", data={"From": STRANGER})
    assert r.status_code == 200
    assert "<Reject" in r.text and "ConversationRelay" not in r.text


def test_twiml_connects_owner_and_asks_for_pin(settings: Settings) -> None:
    with client_for(settings, FakeLLM()) as client:
        r = client.post("/twiml", data={"From": OWNER})
    assert 'url="wss://deskline.example/relay"' in r.text
    assert "PIN" in r.text
    assert 'dtmfDetection="true"' in r.text


def test_twiml_checks_signature(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, verify_twilio_signature=True)
    form = {"From": OWNER, "CallSid": "CA1"}
    sig = sign("https://deskline.example/twiml", form)
    with client_for(settings, FakeLLM()) as client:

        def status(signature: str | None) -> int:
            headers = {"X-Twilio-Signature": signature} if signature else {}
            return client.post("/twiml", data=form, headers=headers).status_code

        assert status(None) == 403
        assert status("bad") == 403
        assert status(sig) == 200


# --- /relay ---


def test_wrong_pins_end_the_call(settings: Settings) -> None:
    with client_for(settings, FakeLLM()) as client, client.websocket_connect("/relay") as ws:
        ws.send_text(setup_msg(OWNER))
        ws.send_text(prompt("one two three four"))
        assert "try" in read_turn(ws)
        ws.send_text(prompt("nine nine nine nine"))
        assert "try" in read_turn(ws)
        ws.send_text(prompt("0000"))
        assert "Goodbye" in read_turn(ws)
        assert read_turn(ws) == "<END>"


def test_stranger_is_hung_up_on(settings: Settings) -> None:
    with client_for(settings, FakeLLM()) as client, client.websocket_connect("/relay") as ws:
        ws.send_text(setup_msg(STRANGER))
        assert read_turn(ws) == "<END>"


def test_keypad_pin_then_task_then_sms(settings: Settings) -> None:
    llm = FakeLLM(
        tool_turn("start_task", {"description": "Find the cheapest flight to Bali next Friday"}),
        text_turn("On it. I'll text you when I have options."),
    )
    notifier = LogNotifier()
    with client_for(settings, llm, notifier) as client, client.websocket_connect("/relay") as ws:
        ws.send_text(setup_msg(OWNER))
        for d in "4821":
            ws.send_text(json.dumps({"type": "dtmf", "digit": d}))
        assert "you're in" in read_turn(ws)

        ws.send_text(prompt("Find me the cheapest flight to Bali next Friday"))
        assert read_turn(ws) == "On it. I'll text you when I have options."

        deadline = time.monotonic() + 5
        while not notifier.sent and time.monotonic() < deadline:
            time.sleep(0.05)

    assert notifier.sent and notifier.sent[0].startswith("Done, task 1 (Find the cheapest flight")
    # The tool result was fed back to the model before it spoke.
    second_request = llm.completions.requests[1]["messages"]
    expected = {
        "role": "tool",
        "tool_call_id": "call_1",
        "content": "queued as task 1 (apps: browser)",
    }
    assert second_request[-1] == expected


def test_demo_callers_get_no_tools(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, demo_mode=True)
    llm = FakeLLM(text_turn("I operate a computer for my owner."))
    with client_for(settings, llm) as client, client.websocket_connect("/relay") as ws:
        ws.send_text(setup_msg(STRANGER))
        ws.send_text(prompt("What can you do?"))
        assert read_turn(ws) == "I operate a computer for my owner."
    assert "tools" not in llm.completions.requests[0] or not llm.completions.requests[0]["tools"]
