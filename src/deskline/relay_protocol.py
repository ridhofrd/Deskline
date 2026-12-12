"""Conversation Relay WebSocket messages.

Reference: https://www.twilio.com/docs/voice/conversationrelay/websocket-messages
Unknown fields are kept rather than rejected, so new Twilio fields don't break calls.
"""

from __future__ import annotations

import json
from typing import Annotated, Any, Literal, cast

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter


class _Incoming(BaseModel):
    model_config = ConfigDict(extra="allow", populate_by_name=True)


class Setup(_Incoming):
    type: Literal["setup"]
    session_id: str = Field("", alias="sessionId")
    call_sid: str = Field("", alias="callSid")
    caller: str = Field("", alias="from")
    called: str = Field("", alias="to")
    direction: str = ""
    custom_parameters: dict[str, Any] = Field(default_factory=dict, alias="customParameters")


class Prompt(_Incoming):
    type: Literal["prompt"]
    voice_prompt: str = Field("", alias="voicePrompt")
    lang: str = ""
    last: bool = True


class Interrupt(_Incoming):
    type: Literal["interrupt"]
    utterance_until_interrupt: str = Field("", alias="utteranceUntilInterrupt")
    duration_until_interrupt_ms: int = Field(0, alias="durationUntilInterruptMs")


class Dtmf(_Incoming):
    type: Literal["dtmf"]
    digit: str = ""


class Error(_Incoming):
    type: Literal["error"]
    description: str = ""


class Unknown(_Incoming):
    type: str


IncomingMessage = Annotated[Setup | Prompt | Interrupt | Dtmf | Error, Field(discriminator="type")]
_known = TypeAdapter[IncomingMessage](IncomingMessage)
_KNOWN_TYPES = {"setup", "prompt", "interrupt", "dtmf", "error"}


def parse_incoming(raw: str) -> IncomingMessage | Unknown:
    data: Any = json.loads(raw)
    if isinstance(data, dict) and cast(dict[str, Any], data).get("type") in _KNOWN_TYPES:
        return _known.validate_python(data)
    return Unknown.model_validate(data)


def text_token(token: str, *, last: bool) -> str:
    """One piece of speech for Twilio to say. Send last=True to finish the turn."""
    return json.dumps({"type": "text", "token": token, "last": last})


def end_session(reason: str = "") -> str:
    """Hang up the Conversation Relay session."""
    return json.dumps({"type": "end", "handoffData": json.dumps({"reason": reason})})
