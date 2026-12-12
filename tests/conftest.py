from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast

import pytest
from openai import AsyncOpenAI
from openai.types.chat import ChatCompletion, ChatCompletionChunk
from pydantic import SecretStr
from twilio.request_validator import RequestValidator

from handover.config import Settings

OWNER = "+15551110000"
STRANGER = "+15559990000"


def make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "twilio_auth_token": SecretStr("test-token"),
        "public_base_url": "https://handover.example",
        "verify_twilio_signature": False,
        "owner_numbers": frozenset({OWNER}),
        "owner_pin": SecretStr("4821"),
        "llm_api_key": SecretStr("fake"),
        "data_dir": tmp_path,
        "worker_headless": True,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)  # pyright: ignore[reportCallIssue]


def sign(url: str, params: dict[str, str]) -> str:
    """The X-Twilio-Signature Twilio would send, for the test auth token."""
    validator = RequestValidator("test-token")
    return str(validator.compute_signature(url, params))  # pyright: ignore[reportUnknownMemberType]


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return make_settings(tmp_path)


def text_turn(text: str) -> list[dict[str, Any]]:
    """Deltas for an assistant turn that only speaks."""
    words = text.split(" ")
    return [{"content": w + (" " if i < len(words) - 1 else "")} for i, w in enumerate(words)]


def tool_turn(
    name: str, arguments: dict[str, Any], call_id: str = "call_1"
) -> list[dict[str, Any]]:
    """Deltas for an assistant turn that calls one tool, with arguments split across chunks."""
    args = json.dumps(arguments)
    half = len(args) // 2
    return [
        {
            "tool_calls": [
                {
                    "index": 0,
                    "id": call_id,
                    "type": "function",
                    "function": {"name": name, "arguments": args[:half]},
                }
            ]
        },
        {"tool_calls": [{"index": 0, "function": {"arguments": args[half:]}}]},
    ]


def _complete(deltas: list[dict[str, Any]]) -> ChatCompletion:
    """Merge streaming-style deltas into one non-streaming response."""
    content = "".join(str(d.get("content", "")) for d in deltas)
    reasoning = "".join(str(d.get("reasoning_content", "")) for d in deltas)
    calls: dict[int, dict[str, Any]] = {}
    for d in deltas:
        for tc in d.get("tool_calls", []):
            c = calls.setdefault(
                tc["index"],
                {"id": "", "type": "function", "function": {"name": "", "arguments": ""}},
            )
            c["id"] = tc.get("id") or c["id"]
            fn = tc.get("function", {})
            c["function"]["name"] = fn.get("name") or c["function"]["name"]
            c["function"]["arguments"] += fn.get("arguments", "")
    message: dict[str, Any] = {"role": "assistant", "content": content or None}
    if calls:
        message["tool_calls"] = list(calls.values())
    if reasoning:
        message["reasoning_content"] = reasoning
    return ChatCompletion.model_validate(
        {
            "id": "x",
            "object": "chat.completion",
            "created": 0,
            "model": "fake",
            "choices": [
                {"index": 0, "message": message, "finish_reason": "tool_calls" if calls else "stop"}
            ],
        }
    )


class _Completions:
    def __init__(self, turns: list[list[dict[str, Any]]]) -> None:
        self._turns = list(turns)
        self.requests: list[dict[str, Any]] = []

    async def create(self, **kwargs: Any) -> AsyncIterator[ChatCompletionChunk] | ChatCompletion:
        # Copy the message list: the caller keeps appending to the same list object.
        self.requests.append({**kwargs, "messages": list(kwargs.get("messages", []))})
        deltas = self._turns.pop(0) if self._turns else text_turn("Okay.")
        if not kwargs.get("stream"):
            return _complete(deltas)

        async def gen() -> AsyncIterator[ChatCompletionChunk]:
            for i, delta in enumerate(deltas):
                yield ChatCompletionChunk.model_validate(
                    {
                        "id": "x",
                        "object": "chat.completion.chunk",
                        "created": 0,
                        "model": "fake",
                        "choices": [
                            {
                                "index": 0,
                                "delta": delta,
                                "finish_reason": "stop" if i == len(deltas) - 1 else None,
                            }
                        ],
                    }
                )

        return gen()


class FakeLLM:
    """Scripted stand-in for AsyncOpenAI: each create() call plays the next turn."""

    def __init__(self, *turns: list[dict[str, Any]]) -> None:
        self.completions = _Completions(list(turns))
        self.chat = self

    def as_client(self) -> AsyncOpenAI:
        return cast(AsyncOpenAI, self)
