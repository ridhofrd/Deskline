"""The hands as a separate process: a Unix-socket server (deskline-hands) and its client.

Wire format: one JSON object per line.
    request:  {"id": 7, "op": "observe" | "describe" | "act" | "frame", "args": {...}}
    response: {"id": 7, "ok": true, "result": ...}  or  {"id": 7, "ok": false, "error": "..."}
Requests carry ids so a dashboard frame doesn't wait behind a slow page load.

The server runs as the hands user (deskline-agent). Only the brain may connect: the socket
is mode 660 in a directory the brain's group owns, and the server also checks the peer's
user id with SO_PEERCRED. The hands read their settings from the environment only, never
from .env, so they never see a secret.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import json
import logging
import os
import pwd
import signal
import socket
import struct
from pathlib import Path
from typing import Annotated, Any, cast

from pydantic import field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from deskline.files_hands import FileHands, parse_shares
from deskline.hands import BrowserHands, BrowserOptions, Hands, LocalHands, ToolError, short_error
from deskline.mcp_hands import McpHands, load_mcp_config
from deskline.terminal_hands import terminal_for
from deskline.worker import TaskFailed

log = logging.getLogger(__name__)

LINE_LIMIT = 8 * 1024 * 1024  # a screenshot is ~200 KB; anything near this is wrong
OPS = frozenset({"observe", "describe", "act", "frame", "call"})


class HandsError(TaskFailed):
    """The hands couldn't be reached or reported an error. Fails the task with this message."""


def _dict(value: object) -> dict[str, Any]:
    return cast(dict[str, Any], value) if isinstance(value, dict) else {}


def _line(message: dict[str, Any]) -> bytes:
    return json.dumps(message, separators=(",", ":")).encode() + b"\n"


# --- client (in the brain) ---


class RemoteHands:
    """Hands in another process, reached over a Unix socket. Reconnects when needed."""

    def __init__(self, path: str | Path, *, timeout: float = 90) -> None:
        self._path = str(path)
        self._timeout = timeout
        self._writer: asyncio.StreamWriter | None = None
        self._listener: asyncio.Task[None] | None = None
        self._pending: dict[int, asyncio.Future[object]] = {}
        self._next_id = 0
        self._connecting = asyncio.Lock()

    async def _connect(self) -> asyncio.StreamWriter:
        async with self._connecting:
            if self._writer is not None and not self._writer.is_closing():
                return self._writer
            try:
                reader, writer = await asyncio.open_unix_connection(self._path, limit=LINE_LIMIT)
            except OSError as exc:
                raise HandsError(
                    f"the agent's hands aren't running ({type(exc).__name__})"
                ) from exc
            self._writer = writer
            self._listener = asyncio.create_task(self._listen(reader, writer))
            return writer

    async def _listen(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while line := await reader.readline():
                message = _dict(json.loads(line))
                request_id = message.get("id")
                waiter = (
                    self._pending.pop(request_id, None) if isinstance(request_id, int) else None
                )
                if waiter is None or waiter.done():
                    continue
                error = str(message.get("error") or "hands error")[:300]
                if message.get("ok") is True:
                    waiter.set_result(message.get("result"))
                elif message.get("kind") == "tool":
                    waiter.set_exception(ToolError(error))  # for the model; the task goes on
                else:
                    waiter.set_exception(HandsError(error))
        except (OSError, ValueError) as exc:  # ValueError: bad JSON or a line over the limit
            log.warning("connection to the hands dropped: %s", type(exc).__name__)
        finally:
            for waiter in self._pending.values():
                if not waiter.done():
                    waiter.set_exception(HandsError("lost the connection to the agent's hands"))
            self._pending.clear()
            if self._writer is writer:
                self._writer = None
            writer.close()

    async def _call(self, op: str, args: dict[str, Any]) -> object:
        writer = await self._connect()
        self._next_id += 1
        request_id = self._next_id
        waiter: asyncio.Future[object] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = waiter
        try:
            writer.write(_line({"id": request_id, "op": op, "args": args}))
            await writer.drain()
            async with asyncio.timeout(self._timeout):
                return await waiter
        except TimeoutError as exc:
            raise HandsError("the agent's hands didn't answer in time") from exc
        except OSError as exc:
            raise HandsError("lost the connection to the agent's hands") from exc
        finally:
            self._pending.pop(request_id, None)

    async def observe(self) -> dict[str, Any]:
        return _dict(await self._call("observe", {}))

    async def describe(self, element_id: int) -> dict[str, Any] | None:
        result = await self._call("describe", {"id": element_id})
        return None if result is None else _dict(result)

    async def act(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        return _dict(await self._call("act", {"name": name, "args": args}))

    async def call(self, tool: str, args: dict[str, Any]) -> object:
        return await self._call("call", {"tool": tool, "args": args})

    async def frame(self) -> bytes | None:
        result = await self._call("frame", {})
        if not isinstance(result, str):
            return None
        try:
            return base64.b64decode(result, validate=True)
        except (binascii.Error, ValueError):
            return None

    async def aclose(self) -> None:
        """Disconnect. The hands process keeps running (and owns its browser)."""
        listener, writer = self._listener, self._writer
        self._listener = self._writer = None
        if writer is not None:
            writer.close()
        if listener is not None:
            listener.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await listener


# --- server (the hands process) ---


def peer_uid(writer: asyncio.StreamWriter) -> int | None:
    sock: socket.socket | None = writer.get_extra_info("socket")
    if sock is None:
        return None
    creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    _pid, uid, _gid = struct.unpack("3i", creds)
    return uid


class HandsServer:
    def __init__(self, hands: Hands, allowed_uids: set[int]) -> None:
        self._hands = hands
        self._allowed = allowed_uids

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        uid = peer_uid(writer)
        if uid not in self._allowed:
            log.warning("refused a connection from uid %s", uid)
            writer.close()
            return
        write_lock = asyncio.Lock()
        running: set[asyncio.Task[None]] = set()
        try:
            while line := await reader.readline():
                job = asyncio.create_task(self._serve_one(line, writer, write_lock))
                running.add(job)
                job.add_done_callback(running.discard)
        except (OSError, ValueError) as exc:
            log.warning("dropped a brain connection: %s", type(exc).__name__)
        finally:
            for job in list(running):
                job.cancel()
            writer.close()

    async def _serve_one(
        self, line: bytes, writer: asyncio.StreamWriter, write_lock: asyncio.Lock
    ) -> None:
        request_id: object = None
        try:
            message = _dict(json.loads(line))
            request_id = message.get("id")
            op = message.get("op")
            if not isinstance(request_id, int) or op not in OPS:
                raise ValueError("bad request")
            result = await self._dispatch(str(op), _dict(message.get("args")))
            response: dict[str, Any] = {"id": request_id, "ok": True, "result": result}
        except asyncio.CancelledError:
            raise
        except ToolError as exc:
            response = {"id": request_id, "ok": False, "kind": "tool", "error": str(exc)}
        except Exception as exc:
            log.warning("request failed: %s", short_error(exc))
            response = {"id": request_id, "ok": False, "error": short_error(exc)}
        async with write_lock:
            with contextlib.suppress(OSError):
                writer.write(_line(response))
                await writer.drain()

    async def _dispatch(self, op: str, args: dict[str, Any]) -> object:
        match op:
            case "observe":
                return await self._hands.observe()
            case "describe":
                return await self._hands.describe(int(args["id"]))
            case "act":
                return await self._hands.act(str(args["name"]), _dict(args.get("args")))
            case "call":
                return await self._hands.call(str(args["tool"]), _dict(args.get("args")))
            case _:  # "frame"
                jpeg = await self._hands.frame()
                return None if jpeg is None else base64.b64encode(jpeg).decode()


def _remove_stale_socket(path: Path) -> None:
    if path.is_socket():
        path.unlink()


async def serve(server: HandsServer, path: Path) -> None:
    """Listen on a Unix socket that only the owner and group can use (mode 660)."""
    await asyncio.to_thread(_remove_stale_socket, path)
    old = os.umask(0o117)  # created 660 from the start, not chmod-ed afterwards
    try:
        listener = await asyncio.start_unix_server(server.handle, path=str(path), limit=LINE_LIMIT)
    finally:
        os.umask(old)
    log.info("hands listening on %s", path)
    async with listener:
        await listener.serve_forever()


class HandsSettings(BaseSettings):
    """The hands' settings: environment variables only, never .env (it holds the secrets)."""

    model_config = SettingsConfigDict(env_file=None, extra="ignore")

    hands_socket: Path = Path("/run/deskline/hands.sock")
    # Users allowed to connect besides the hands' own user: the brain.
    hands_allowed_users: Annotated[frozenset[str], NoDecode] = frozenset({"deskline"})
    # The browser profile, the trash folder and the terminal's folder live here.
    hands_data_dir: Path = Path("data/hands")
    # Shared folders, as in .env: "Name=/path:rw;Other=/path:ro". The installer points
    # these at the folders it mounts for the hands.
    shares: str = ""
    # Holds to-phone and from-phone.
    transfer_dir: Path = Path("data/transfer")
    upload_max_mb: int = 100
    # MCP servers the agent may use (see mcp_hands.py); none if unset.
    mcp_config: Path | None = None
    worker_headless: bool = False
    worker_browser_path: str = ""
    worker_allow_private_hosts: bool = False

    @field_validator("hands_allowed_users", mode="before")
    @classmethod
    def _split(cls, value: object) -> object:
        if isinstance(value, str):
            return frozenset(n.strip() for n in value.split(",") if n.strip())
        return value


def allowed_uids(users: frozenset[str]) -> set[int]:
    uids = {os.getuid()}
    for name in users:
        try:
            uids.add(pwd.getpwnam(name).pw_uid)
        except KeyError:
            log.info("user %s doesn't exist; not allowing it", name)
    return uids


async def _run(settings: HandsSettings) -> None:
    browser = BrowserHands(
        BrowserOptions(
            profile_dir=settings.hands_data_dir / "browser-profile",
            headless=settings.worker_headless,
            browser_path=settings.worker_browser_path,
            allow_private_hosts=settings.worker_allow_private_hosts,
        )
    )
    files = FileHands(
        parse_shares(settings.shares),
        settings.transfer_dir,
        settings.hands_data_dir / "trash",
        upload_max_bytes=settings.upload_max_mb * 1024 * 1024,
    )
    terminal = terminal_for(
        parse_shares(settings.shares), settings.transfer_dir, settings.hands_data_dir
    )
    mcp = McpHands(load_mcp_config(settings.mcp_config))
    hands = LocalHands(browser, files, terminal, mcp)
    main = asyncio.current_task()
    loop = asyncio.get_running_loop()
    if main is not None:
        loop.add_signal_handler(signal.SIGTERM, main.cancel)
    try:
        await serve(
            HandsServer(hands, allowed_uids(settings.hands_allowed_users)), settings.hands_socket
        )
    finally:
        await hands.aclose()


def main() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    with contextlib.suppress(KeyboardInterrupt, asyncio.CancelledError):
        asyncio.run(_run(HandsSettings()))
