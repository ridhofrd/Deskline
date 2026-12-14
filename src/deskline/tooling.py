"""What every app gives the agent loop: its tools, a risk check per call, and the call."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from openai.types.chat import ChatCompletionToolParam

from deskline.permissions import Risk


@dataclass(frozen=True, slots=True)
class Check:
    """How risky a tool call is, and what the owner would be asked to approve."""

    risk: Risk
    summary: str
    outbound: bool = False  # reaches the internet (the taint rule applies)
    reads_private: bool = False  # reads the owner's data (taints the task afterwards)
    handoff: bool = False  # needs the owner to do something: always asked, whatever the policy


@dataclass(frozen=True, slots=True)
class Done:
    """What a tool call did: for the model, for the log, and an optional screenshot."""

    outcome: str
    note: str
    screenshot: str | None = None


class App(Protocol):
    name: str

    @property
    def tools(self) -> list[ChatCompletionToolParam]: ...

    async def guide(self) -> str:
        """Instructions for the model about this app, for the system prompt."""
        ...

    async def view(self) -> str | None:
        """What the model sees of this app at the start of a step (None: nothing)."""
        ...

    async def check(self, tool: str, args: dict[str, Any]) -> Check: ...

    async def run(self, tool: str, args: dict[str, Any]) -> Done: ...

    def summary(self) -> tuple[str, int]:
        """Extra text for the owner's result, and how many files are ready for the phone."""
        ...


def fn(
    name: str, description: str, props: dict[str, Any], required: list[str]
) -> ChatCompletionToolParam:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {"type": "object", "properties": props, "required": required},
        },
    }
