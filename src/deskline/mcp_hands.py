"""MCP servers, run by the hands as the agent's user: never in the brain.

Only servers listed in the MCP config file are started (MCP_CONFIG; the installer puts it at
/etc/deskline-agent/mcp.json). The format:

    {"servers": {
        "weather": {
            "command": "/usr/bin/weather-mcp", "args": [], "env": {},
            "tools": {"get_forecast": {"risk": "read"}, "save_note": {"private": true}}
        }
    }}

"tools" is optional: it overrides a tool's risk (read, change or send) when the server's own
hints are wrong, and marks tools whose results are private (they taint the task).

Each server runs in its own asyncio task that holds the MCP session open; calls reach it
through a queue, because the SDK's streams must be opened and closed in the same task.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

log = logging.getLogger(__name__)

SERVER_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,29}")
RISKS = ("read", "change", "send")
CALL_TIMEOUT = 60.0
START_TIMEOUT = 30.0
MAX_RESULT = 30_000
MAX_TOOLS = 40


class McpError(Exception):
    """A server is missing, failed or refused; the message is for the model or the owner."""


@dataclass(frozen=True, slots=True)
class McpServer:
    name: str
    command: str
    args: list[str] = field(default_factory=lambda: [])
    env: dict[str, str] = field(default_factory=lambda: {})
    overrides: dict[str, dict[str, Any]] = field(default_factory=lambda: {})


def _dict(value: object) -> dict[str, Any]:
    return cast(dict[str, Any], value) if isinstance(value, dict) else {}


def parse_mcp_config(text: str) -> list[McpServer]:
    """Read the config, refusing anything malformed (the hands won't start with a bad one)."""
    data = _dict(json.loads(text))
    servers: list[McpServer] = []
    for name, raw in _dict(data.get("servers")).items():
        if not SERVER_NAME.fullmatch(name):
            raise ValueError(f"MCP server name {name!r}: use a-z, 0-9, - and _ (up to 30)")
        spec = _dict(raw)
        command = spec.get("command")
        if not isinstance(command, str) or not command:
            raise ValueError(f"MCP server {name}: command is missing")
        args = spec.get("args", [])
        if not isinstance(args, list) or not all(isinstance(a, str) for a in args):  # pyright: ignore[reportUnknownVariableType]
            raise ValueError(f"MCP server {name}: args must be a list of strings")
        env = _dict(spec.get("env"))
        if not all(isinstance(v, str) for v in env.values()):
            raise ValueError(f"MCP server {name}: env values must be strings")
        overrides: dict[str, dict[str, Any]] = {}
        for tool, extra in _dict(spec.get("tools")).items():
            rule = _dict(extra)
            risk = rule.get("risk")
            if risk is not None and risk not in RISKS:
                raise ValueError(f"MCP tool {name}.{tool}: risk must be read, change or send")
            overrides[str(tool)] = {"risk": risk, "private": rule.get("private") is True}
        servers.append(
            McpServer(name, command, cast(list[str], args), cast(dict[str, str], env), overrides)
        )
    return servers


def load_mcp_config(path: Path | None) -> list[McpServer]:
    if path is None or str(path) in ("", "."):  # unset, or set to nothing
        return []
    if not path.is_file():
        log.warning("MCP config %s not found; no MCP servers", path)
        return []
    return parse_mcp_config(path.read_text())


type _Job = tuple[str, dict[str, Any], asyncio.Future[Any]]


class _Connection:
    """One running server: its session lives in `_serve`, jobs come through the queue."""

    def __init__(self, server: McpServer) -> None:
        self.server = server
        self.tools: list[dict[str, Any]] = []
        self._jobs: asyncio.Queue[_Job | None] = asyncio.Queue()
        self._ready: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._task = asyncio.create_task(self._serve(), name=f"mcp-{server.name}")

    async def ready(self) -> None:
        await asyncio.wait_for(asyncio.shield(self._ready), START_TIMEOUT)

    async def call(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        await self._jobs.put((tool, arguments, future))
        return cast(dict[str, Any], await asyncio.wait_for(future, CALL_TIMEOUT))

    async def close(self) -> None:
        await self._jobs.put(None)
        try:
            await asyncio.wait_for(self._task, 10)
        except (TimeoutError, Exception):
            self._task.cancel()
            with contextlib.suppress(BaseException):
                await self._task

    async def _serve(self) -> None:
        server = self.server
        params = StdioServerParameters(command=server.command, args=server.args, env=server.env)
        try:
            async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
                await session.initialize()
                listed = await session.list_tools()
                self.tools = [self._describe(t) for t in listed.tools[:MAX_TOOLS]]
                self._ready.set_result(None)
                while (job := await self._jobs.get()) is not None:
                    tool, arguments, future = job
                    try:
                        result = await session.call_tool(tool, arguments)
                    except Exception as exc:
                        if not future.done():
                            future.set_exception(McpError(f"{type(exc).__name__}: {exc}"[:300]))
                        continue
                    if not future.done():
                        future.set_result(_result(result))
        except Exception as exc:
            log.warning("MCP server %s stopped: %s", server.name, type(exc).__name__)
            if not self._ready.done():
                self._ready.set_exception(McpError(f"the {server.name} server didn't start"))
            while not self._jobs.empty():
                job = self._jobs.get_nowait()
                if job is not None and not job[2].done():
                    job[2].set_exception(McpError(f"the {server.name} server stopped"))

    def _describe(self, tool: Any) -> dict[str, Any]:
        hints = tool.annotations
        rule = self.server.overrides.get(tool.name, {})
        schema = _dict(cast(object, tool.input_schema))
        return {
            "name": str(tool.name)[:64],
            "description": str(tool.description or "")[:500],
            "schema": schema,
            "read_only": bool(hints and hints.read_only_hint is True),
            "destructive": not (hints and hints.destructive_hint is False),
            "open_world": not (hints and hints.open_world_hint is False),
            "risk": rule.get("risk"),
            "private": bool(rule.get("private")),
        }


def _result(result: Any) -> dict[str, Any]:
    parts: list[str] = []
    for item in result.content:
        if getattr(item, "type", "") == "text":
            parts.append(str(item.text))
        else:
            parts.append(f"[{getattr(item, 'type', 'content')} not shown]")
    text = "\n".join(parts)
    if len(text) > MAX_RESULT:
        text = text[:MAX_RESULT] + "\n[cut off]"
    return {"text": text, "error": bool(result.is_error)}


class McpHands:
    def __init__(self, servers: list[McpServer]) -> None:
        self._servers = {s.name: s for s in servers}
        self._running: dict[str, _Connection] = {}
        self._lock = asyncio.Lock()

    async def _connection(self, name: str) -> _Connection:
        async with self._lock:
            conn = self._running.get(name)
            if conn is None:
                server = self._servers.get(name)
                if server is None:
                    raise McpError(f"there is no MCP server called {name}")
                conn = self._running[name] = _Connection(server)
        try:
            await conn.ready()
        except (McpError, TimeoutError) as exc:
            self._running.pop(name, None)
            await conn.close()
            raise McpError(f"the {name} server didn't start") from exc
        return conn

    async def call(self, op: str, args: dict[str, Any]) -> object:
        if op == "servers":
            listed: list[dict[str, Any]] = []
            for name in self._servers:
                try:
                    conn = await self._connection(name)
                except McpError as exc:
                    log.warning("%s", exc)
                    continue
                listed.append({"name": name, "tools": conn.tools})
            return listed
        if op == "call":
            conn = await self._connection(str(args.get("server", "")))
            tool = str(args.get("tool", ""))
            if tool not in {t["name"] for t in conn.tools}:
                raise McpError(f"the {conn.server.name} server has no tool {tool}")
            return await conn.call(tool, _dict(args.get("arguments")))
        raise McpError(f"unknown MCP operation {op}")

    async def aclose(self) -> None:
        running, self._running = list(self._running.values()), {}
        for conn in running:
            await conn.close()
