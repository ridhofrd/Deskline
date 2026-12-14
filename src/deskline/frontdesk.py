"""The front desk: the part of the agent that talks on the phone.

It keeps replies short and quick, and hands real work to the task queue through tools.
It never touches the computer itself.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any, cast

from openai import AsyncOpenAI, omit
from openai.types.chat import ChatCompletionMessageParam, ChatCompletionToolParam

from deskline.config import Settings
from deskline.tasks import ACTIVE, Task, TaskStore

log = logging.getLogger(__name__)

MAX_TOOL_ROUNDS = 3
# Said when the model returns nothing, so a caller never hears dead air.
FALLBACK_REPLY = "Sorry, I lost my train of thought. Could you say that again?"


def system_prompt(settings: Settings, *, owner: bool) -> str:
    who = (
        "You are talking to your owner."
        if owner
        else "This caller is a guest trying a demo. You cannot start tasks for guests;"
        " explain what you can do for your owner instead, and be charming about it."
    )
    return f"""You are {settings.agent_name}, a voice assistant that operates a computer
for its owner. You are speaking on a live phone call, so everything you write is read aloud.

How to speak:
- Keep replies to one or two short sentences. Callers can't skim.
- Plain words only: no markdown, lists, emoji, URLs or symbols.
- Say numbers the way a person would say them.
- If the caller interrupts or changes their mind, follow the new request.

How to work:
- Real work (browsing, looking things up, filling forms, using apps) is done by a background
  worker, through the start_task tool. Write the task description so the worker can do it
  without the conversation: include every detail the caller gave.
- Give each task only the apps it needs: {_apps_help(settings)}
  When you confirm the task, mention any app other than the browser it will use.
- If something important is missing, ask one short question before starting the task.
- After starting a task, tell the caller you're on it and that you'll text them when done.
- Use task_status to answer questions about progress. Never invent progress.
- Never claim you've done something on the computer yourself.

{who}
The local time is {time.strftime("%A %d %B %Y, %H:%M")}."""


APP_HELP = {
    "browser": "browser for the web (the default)",
    "files": "files for the owner's shared folders and for sending files to their phone",
    "terminal": "terminal for shell commands on the computer (the owner approves each one)",
}


def _apps_help(settings: Settings) -> str:
    enabled = [a for a in APP_HELP if a in settings.deskline_apps]
    return "; ".join(APP_HELP[a] for a in enabled) + "."


def tools(settings: Settings) -> list[ChatCompletionToolParam]:
    enabled = [a for a in APP_HELP if a in settings.deskline_apps]
    return [
        {
            "type": "function",
            "function": {
                "name": "start_task",
                "description": "Queue a task for the background worker that operates the computer.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "description": {
                            "type": "string",
                            "description": "Complete, self-contained instructions for the worker.",
                        },
                        "apps": {
                            "type": "array",
                            "items": {"type": "string", "enum": enabled},
                            "description": "The apps the worker may use. Default: browser.",
                        },
                    },
                    "required": ["description"],
                },
            },
        },
        *TOOLS,
    ]


TOOLS: list[ChatCompletionToolParam] = [
    {
        "type": "function",
        "function": {
            "name": "task_status",
            "description": "Get the status and latest progress of recent tasks.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "cancel_task",
            "description": "Cancel a queued or running task.",
            "parameters": {
                "type": "object",
                "properties": {"task_id": {"type": "integer"}},
                "required": ["task_id"],
            },
        },
    },
]


def _describe(task: Task) -> str:
    parts = [f"task {task.id}: {task.description} [{task.status}]"]
    if task.progress:
        parts.append(f"progress: {task.progress}")
    if task.result:
        parts.append(f"result: {task.result}")
    return "; ".join(parts)


@dataclass
class _PendingCall:
    id: str = ""
    name: str = ""
    arguments: str = ""


@dataclass
class FrontDesk:
    settings: Settings
    store: TaskStore
    llm: AsyncOpenAI
    caller: str
    owner: bool
    cancel_running: Callable[[int], None] = lambda _task_id: None
    messages: list[ChatCompletionMessageParam] = field(default_factory=lambda: [])

    def __post_init__(self) -> None:
        self.messages = [
            {"role": "system", "content": system_prompt(self.settings, owner=self.owner)}
        ]

    async def reply(self, user_text: str) -> AsyncIterator[str]:
        """Stream the spoken reply to what the caller said, running tools as needed."""
        self.messages.append({"role": "user", "content": user_text})
        said_before = False  # text from an earlier round, before a tool call
        for _ in range(MAX_TOOL_ROUNDS + 1):
            spoken: list[str] = []
            reasoning: list[str] = []
            calls: dict[int, _PendingCall] = {}
            finish: str | None = None
            stream = await self.llm.chat.completions.create(
                model=self.settings.llm_model,
                messages=self.messages,
                tools=tools(self.settings) if self.owner else omit,
                max_tokens=self.settings.llm_max_tokens,
                stream=True,
                extra_body=self.settings.llm_extra_body or None,
            )
            async for chunk in stream:
                if not chunk.choices:
                    continue
                finish = chunk.choices[0].finish_reason or finish
                delta = chunk.choices[0].delta
                # DeepSeek's thinking mode streams its reasoning in a non-standard field.
                thought = getattr(delta, "reasoning_content", None)
                if isinstance(thought, str):
                    reasoning.append(thought)
                if delta.content:
                    if said_before and not spoken and not delta.content[0].isspace():
                        yield " "  # "Let me check." + "Found it." must not run together
                    spoken.append(delta.content)
                    yield delta.content
                for tc in delta.tool_calls or []:
                    pending = calls.setdefault(tc.index, _PendingCall())
                    if tc.id:
                        pending.id = tc.id
                    if tc.function and tc.function.name:
                        pending.name = tc.function.name
                    if tc.function and tc.function.arguments:
                        pending.arguments += tc.function.arguments

            if not calls and not spoken:
                # Reasoning models can spend the whole token budget thinking (finish_reason
                # "length") and say nothing. Never leave the caller in silence.
                log.warning(
                    "empty reply for caller %s (finish_reason=%s); if 'length', raise "
                    "LLM_MAX_TOKENS or lower the model's reasoning effort",
                    self.caller,
                    finish,
                )
                spoken.append(FALLBACK_REPLY)
                yield FALLBACK_REPLY

            assistant: dict[str, Any] = {"role": "assistant", "content": "".join(spoken)}
            if reasoning:
                # With tools and thinking on, DeepSeek returns 400 unless every earlier
                # turn's reasoning is sent back, so keep it in the history.
                assistant["reasoning_content"] = "".join(reasoning)
            if calls:
                assistant["tool_calls"] = [
                    {
                        "id": c.id,
                        "type": "function",
                        "function": {"name": c.name, "arguments": c.arguments or "{}"},
                    }
                    for c in calls.values()
                ]
            self.messages.append(cast(ChatCompletionMessageParam, assistant))
            if not calls:
                return
            said_before = said_before or bool(spoken)
            for c in calls.values():
                result = await self._run_tool(c.name, c.arguments)
                self.messages.append({"role": "tool", "tool_call_id": c.id, "content": result})
        log.warning("tool-round limit reached for caller %s", self.caller)

    def interrupted(self, heard: str) -> None:
        """The caller cut us off. Keep only what they actually heard in the history."""
        for msg in reversed(self.messages):
            if msg["role"] == "assistant":
                msg["content"] = heard + " [interrupted by caller]" if heard else "[interrupted]"
                return

    async def _run_tool(self, name: str, raw_args: str) -> str:
        if not self.owner:
            return "error: tools are not available to guests"
        try:
            args: dict[str, Any] = json.loads(raw_args or "{}")
        except json.JSONDecodeError:
            return "error: arguments were not valid JSON"
        log.info("tool %s %s", name, args)

        if name == "start_task":
            description = str(args.get("description", "")).strip()
            if not description:
                return "error: description is empty"
            raw_apps = args.get("apps")
            wanted = [str(a).lower() for a in raw_apps] if isinstance(raw_apps, list) else []  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]
            unknown = [a for a in wanted if a not in self.settings.deskline_apps]
            if unknown:
                return f"error: these apps aren't available: {', '.join(unknown)}"
            apps = tuple(wanted) or ("browser",)
            task = await self.store.create(description, caller=self.caller, apps=apps)
            return f"queued as task {task.id} (apps: {', '.join(task.apps)})"

        if name == "task_status":
            tasks = await self.store.recent()
            if not tasks:
                return "there are no tasks yet"
            return "\n".join(_describe(t) for t in tasks)

        if name == "cancel_task":
            try:
                task_id = int(args.get("task_id", -1))
            except (TypeError, ValueError):
                return "error: task_id must be a number"
            task = await self.store.get(task_id)
            if task is None:
                return f"error: no task {task_id}"
            if task.status not in ACTIVE:
                return f"task {task_id} already finished ({task.status})"
            await self.store.cancel(task_id)
            self.cancel_running(task_id)
            return f"task {task_id} cancelled"

        return f"error: unknown tool {name}"


def make_llm(settings: Settings) -> AsyncOpenAI:
    return AsyncOpenAI(
        base_url=settings.llm_base_url, api_key=settings.llm_api_key.get_secret_value()
    )
