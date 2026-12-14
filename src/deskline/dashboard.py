"""The web dashboard: watch the agent's screen live, read the task log, stop or start tasks.

Every /api route except login and me needs a valid session. All responses get strict
security headers (see app.py), and the page renders every piece of text as plain text,
because task results and step notes can contain words taken from untrusted web pages.
"""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import AsyncIterator
from importlib import resources
from typing import Any, Literal, cast
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, StreamingResponse
from pydantic import BaseModel, Field
from starlette.datastructures import UploadFile
from twilio.jwt.access_token import AccessToken
from twilio.jwt.access_token.grants import VoiceGrant

from deskline.auth import SESSION_COOKIE, SESSION_SECONDS, DashboardAuth, Login
from deskline.config import KNOWN_APPS, Settings
from deskline.files_hands import MAX_CHUNK, TRANSFER
from deskline.hands import ToolError
from deskline.live import LiveFeed
from deskline.mcp_app import enabled_apps
from deskline.security import BROWSER_IDENTITY
from deskline.services import Services
from deskline.tasks import ACTIVE, Approval, Status, Task, TaskStore
from deskline.terminal_hands import KEYS, MAX_TYPE
from deskline.usage import LimitReached

STATIC = resources.files("deskline") / "static"
MAX_TASK_LENGTH = 2000
EVENT_PING_SECONDS = 15.0
VOICE_TOKEN_SECONDS = 3600  # the page asks for a new one before it runs out

# Files the page may load, and nothing else on disk: name -> (path under static/, type).
STATIC_FILES = {
    "dashboard.css": ("dashboard.css", "text/css"),
    "dashboard.js": ("dashboard.js", "text/javascript"),
    "twilio-voice.min.js": ("vendor/twilio-voice.min.js", "text/javascript"),
}

router = APIRouter()


class LoginBody(BaseModel):
    password: str = Field(max_length=256)


class Decide(BaseModel):
    approve: bool


class NewTask(BaseModel):
    description: str = Field(min_length=1, max_length=MAX_TASK_LENGTH)
    apps: list[str] = Field(default_factory=lambda: ["browser"], max_length=len(KNOWN_APPS))


def _auth(request: Request) -> DashboardAuth:
    return cast(DashboardAuth, request.app.state.auth)


def _feed(request: Request) -> LiveFeed:
    return cast(LiveFeed, request.app.state.feed)


def _services(request: Request) -> Services:
    return cast(Services, request.app.state.services)


def _same_origin(request: Request) -> None:
    """Refuse state-changing requests sent by other websites (on top of SameSite cookies)."""
    origin = request.headers.get("origin")
    if origin is None:
        return
    allowed = {
        f"{request.url.scheme}://{request.headers.get('host', '')}",
        _services(request).settings.public_base_url,
    }
    if origin.rstrip("/") not in allowed:
        raise HTTPException(status_code=403, detail="cross-site request refused")


def require_owner(request: Request) -> None:
    if not _auth(request).session_is_valid(request.cookies.get(SESSION_COOKIE)):
        raise HTTPException(status_code=401, detail="log in first")


def _task_json(task: Task) -> dict[str, Any]:
    return {
        "id": task.id,
        "description": task.description,
        "status": str(task.status),
        "progress": task.progress,
        "result": task.result,
        "created_at": task.created_at,
        "updated_at": task.updated_at,
        "apps": list(task.apps),
    }


def _approval_json(approval: Approval) -> dict[str, Any]:
    return {
        "id": approval.id,
        "task_id": approval.task_id,
        "action": approval.action,
        "summary": approval.summary,
        "risk": approval.risk,
        "status": approval.status,
        "created_at": approval.created_at,
    }


async def _with_approval(store: TaskStore, task: Task) -> dict[str, Any]:
    """The task, plus the action it is waiting for the owner to approve, if any."""
    data = _task_json(task)
    pending = await store.pending_approval(task.id) if task.status == Status.WAITING else None
    data["approval"] = _approval_json(pending) if pending else None
    return data


# --- page ---


@router.get("/", response_class=HTMLResponse)
async def page() -> HTMLResponse:
    return HTMLResponse((STATIC / "dashboard.html").read_text(encoding="utf-8"))


@router.get("/static/{name}")
async def static_file(name: str) -> Response:
    if name not in STATIC_FILES:  # a fixed list: nothing else on disk can be reached
        raise HTTPException(status_code=404)
    path, media_type = STATIC_FILES[name]
    return Response(
        (STATIC / path).read_bytes(),
        media_type=media_type,
        headers={"Cache-Control": "no-cache"},  # revalidate, so updates show up at once
    )


# --- session ---


@router.get("/api/me")
async def me(request: Request) -> dict[str, Any]:
    auth = _auth(request)
    return {
        "enabled": auth.enabled,
        "logged_in": auth.session_is_valid(request.cookies.get(SESSION_COOKIE)),
        "agent_name": _services(request).settings.agent_name,
        "calling": _services(request).settings.browser_calling_ready,
        "apps": enabled_apps(_services(request).settings, _services(request).catalog),
    }


@router.post("/api/login", dependencies=[Depends(_same_origin)])
async def login(body: LoginBody, request: Request, response: Response) -> dict[str, bool]:
    auth = _auth(request)
    result = auth.login(body.password)
    if result is Login.LOCKED:
        raise HTTPException(status_code=429, detail="too many attempts, try again later")
    if result is Login.WRONG:
        await asyncio.sleep(1)  # slows down guessing
        raise HTTPException(status_code=401, detail="wrong password")
    settings = _services(request).settings
    response.set_cookie(
        SESSION_COOKIE,
        auth.issue(),
        max_age=SESSION_SECONDS,
        httponly=True,
        samesite="strict",
        secure=settings.public_base_url.startswith("https://") or request.url.scheme == "https",
        path="/",
    )
    return {"ok": True}


@router.post("/api/logout", dependencies=[Depends(_same_origin)])
async def logout(response: Response) -> dict[str, bool]:
    response.delete_cookie(SESSION_COOKIE, path="/")
    return {"ok": True}


# --- tasks ---


@router.get("/api/tasks", dependencies=[Depends(require_owner)])
async def list_tasks(request: Request) -> list[dict[str, Any]]:
    store = _services(request).store
    return [await _with_approval(store, t) for t in await store.recent(20)]


@router.post("/api/tasks", dependencies=[Depends(require_owner), Depends(_same_origin)])
async def create_task(body: NewTask, request: Request) -> dict[str, Any]:
    description = body.description.strip()
    if not description:
        raise HTTPException(status_code=422, detail="the task is empty")
    settings = _services(request).settings
    apps = tuple(dict.fromkeys(a.lower() for a in body.apps)) or ("browser",)
    unknown = [a for a in apps if a not in enabled_apps(settings, _services(request).catalog)]
    if unknown:
        raise HTTPException(status_code=422, detail=f"apps not enabled: {', '.join(unknown)}")
    try:
        await _services(request).usage.check_new_task()
    except LimitReached as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    task = await _services(request).store.create(description, caller="dashboard", apps=apps)
    return _task_json(task)


@router.get("/api/usage", dependencies=[Depends(require_owner)])
async def usage(request: Request) -> dict[str, int]:
    """Today's model requests and the last day's tasks, with the limits (0: none)."""
    return await _services(request).usage.summary()


@router.get("/api/tasks/{task_id}", dependencies=[Depends(require_owner)])
async def get_task(task_id: int, request: Request) -> dict[str, Any]:
    store = _services(request).store
    task = await store.get(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="no such task")
    steps = await store.steps(task_id)
    data = await _with_approval(store, task)
    return {**data, "steps": [{"at": at, "note": note} for at, note in steps]}


@router.post(
    "/api/tasks/{task_id}/stop", dependencies=[Depends(require_owner), Depends(_same_origin)]
)
async def stop_task(task_id: int, request: Request) -> dict[str, Any]:
    services = _services(request)
    task = await services.store.get(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="no such task")
    if task.status not in ACTIVE:
        return {"stopped": False, "status": str(task.status)}
    await services.store.cancel(task_id)
    services.worker.cancel_current(task_id)  # stops the browser loop itself, not just the label
    return {"stopped": True, "status": "cancelled"}


@router.delete("/api/tasks/{task_id}", dependencies=[Depends(require_owner), Depends(_same_origin)])
async def delete_task(task_id: int, request: Request) -> dict[str, Any]:
    """Delete a finished task with its log and approvals. A running task must be stopped first."""
    store = _services(request).store
    task = await store.get(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="no such task")
    if not await store.delete(task_id):
        raise HTTPException(status_code=409, detail="stop the task before deleting it")
    return {"deleted": True}


@router.post(
    "/api/approvals/{approval_id}", dependencies=[Depends(require_owner), Depends(_same_origin)]
)
async def decide_approval(approval_id: int, body: Decide, request: Request) -> dict[str, Any]:
    services = _services(request)
    if await services.store.get_approval(approval_id) is None:
        raise HTTPException(status_code=404, detail="no such approval")
    if not await services.worker.decide(approval_id, body.approve):
        raise HTTPException(status_code=409, detail="this was already decided")
    approval = await services.store.get_approval(approval_id)
    return _approval_json(approval) if approval else {}


# --- calling from the browser ---


def voice_token(settings: Settings, ttl: int = VOICE_TOKEN_SECONDS) -> str:
    """A Twilio access token that lets this browser place calls through the TwiML App.

    It can only call out (no incoming calls), and only as the owner's dashboard identity.
    """
    token = AccessToken(
        settings.twilio_account_sid,
        settings.twilio_api_key_sid,
        settings.twilio_api_key_secret.get_secret_value(),
        identity=BROWSER_IDENTITY,
        ttl=ttl,
    )
    token.add_grant(  # pyright: ignore[reportUnknownMemberType]
        VoiceGrant(outgoing_application_sid=settings.twilio_twiml_app_sid, incoming_allow=False)
    )
    return str(token.to_jwt())  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]


@router.post("/api/voice-token", dependencies=[Depends(require_owner), Depends(_same_origin)])
async def new_voice_token(request: Request) -> Response:
    settings = _services(request).settings
    if not settings.browser_calling_ready:
        raise HTTPException(status_code=503, detail="browser calling is not set up")
    return Response(
        json.dumps({"token": voice_token(settings), "ttl": VOICE_TOKEN_SECONDS}),
        media_type="application/json",
        headers={"Cache-Control": "no-store"},
    )


# --- live ---


@router.get("/api/frame.jpg", dependencies=[Depends(require_owner)])
async def frame(request: Request) -> Response:
    feed = _feed(request)
    if feed.frame is None:
        return Response(status_code=204)
    return Response(
        feed.frame,
        media_type="image/jpeg",
        headers={"Cache-Control": "no-store", "X-Task-Id": str(feed.frame_task or "")},
    )


@router.get("/api/events", dependencies=[Depends(require_owner)])
async def events(request: Request) -> StreamingResponse:
    feed = _feed(request)

    async def stream() -> AsyncIterator[str]:
        with feed.subscribe() as queue:
            yield "retry: 3000\n\n"
            while not await request.is_disconnected():
                try:
                    event = await asyncio.wait_for(queue.get(), EVENT_PING_SECONDS)
                except TimeoutError:
                    yield ": ping\n\n"  # keeps tunnels and proxies from closing the stream
                    continue
                yield f"data: {json.dumps(event)}\n\n"

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


# --- files: the phone transfer folders (and the shared folders, read-only here) ---


async def _files(request: Request, op: str, args: dict[str, Any]) -> dict[str, Any]:
    try:
        result = await _services(request).hands.call(f"files.{op}", args)
    except ToolError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return cast(dict[str, Any], result) if isinstance(result, dict) else {"items": result}


@router.get("/api/files", dependencies=[Depends(require_owner)])
async def list_files(request: Request, path: str = "") -> dict[str, Any]:
    """The shared folders (no path), or what's in one folder."""
    if not path:
        return {"shares": (await _files(request, "shares", {}))["items"]}
    return await _files(request, "list", {"path": path})


@router.get("/api/files/download", dependencies=[Depends(require_owner)])
async def download(request: Request, path: str) -> StreamingResponse:
    first = await _files(request, "read_chunk", {"path": path, "offset": 0, "size": MAX_CHUNK})
    name = str(first.get("name", "download"))

    async def chunks() -> AsyncIterator[bytes]:
        part, offset = first, 0
        while True:
            data = base64.b64decode(str(part.get("data", "")))
            yield data
            offset += len(data)
            if part.get("eof") or not data:
                return
            part = await _files(request, "read_chunk", {"path": path, "offset": offset})

    return StreamingResponse(
        chunks(),
        media_type="application/octet-stream",
        headers={
            # Always a download, never shown as a page: files can hold anything.
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}",
            "Content-Security-Policy": "sandbox; default-src 'none'",
            "Cache-Control": "no-store",
        },
    )


@router.post("/api/files/upload", dependencies=[Depends(require_owner), Depends(_same_origin)])
async def upload(request: Request) -> dict[str, Any]:
    """Save a file from the phone into from-phone (form field "file")."""
    limit = _services(request).settings.upload_max_mb * 1024 * 1024
    # Checked before the body is read; the server refuses bodies longer than declared.
    declared = request.headers.get("content-length")
    if declared is None or not declared.isdigit():
        raise HTTPException(status_code=411, detail="the upload needs a Content-Length")
    if int(declared) > limit + 64 * 1024:
        raise HTTPException(status_code=413, detail="the file is too large")
    form = await request.form(max_files=1, max_fields=1)
    file = form.get("file")
    if not isinstance(file, UploadFile):
        raise HTTPException(status_code=422, detail="no file in the upload")
    begun = await _files(request, "upload_begin", {"name": file.filename or "upload"})
    upload_id = str(begun.get("upload_id", ""))
    size = 0
    try:
        while chunk := await file.read(MAX_CHUNK):
            size += len(chunk)
            if size > limit:
                raise HTTPException(status_code=413, detail="the file is too large")
            data = base64.b64encode(chunk).decode()
            await _files(request, "upload_chunk", {"upload_id": upload_id, "data": data})
        return await _files(request, "upload_end", {"upload_id": upload_id})
    except BaseException:
        await _files(request, "upload_abort", {"upload_id": upload_id})
        raise


@router.delete("/api/files", dependencies=[Depends(require_owner), Depends(_same_origin)])
async def delete_file(request: Request, path: str) -> dict[str, Any]:
    """Remove a file from to-phone or from-phone (it goes to the trash)."""
    if path.split("/", 1)[0] not in TRANSFER:
        raise HTTPException(status_code=403, detail="only to-phone and from-phone files")
    return await _files(request, "delete", {"path": path})


# --- terminal and take-over ---


class TakeBody(BaseModel):
    password: str = Field(max_length=256)


class TypeBody(BaseModel):
    text: str = Field(default="", max_length=MAX_TYPE)
    enter: bool = False


class KeyBody(BaseModel):
    key: str = Field(max_length=20)


def _terminal_on(request: Request) -> None:
    if "terminal" not in _services(request).settings.deskline_apps:
        raise HTTPException(status_code=404, detail="the terminal app is off")


async def _terminal(request: Request, op: str, args: dict[str, Any]) -> dict[str, Any]:
    try:
        result = await _services(request).hands.call(f"terminal.{op}", args)
    except ToolError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    data = cast(dict[str, Any], result) if isinstance(result, dict) else {}
    return {
        "screen": str(data.get("screen", "")),
        "busy": bool(data.get("busy")),
        "yours": _services(request).takeover.held("terminal"),
    }


async def _log_owner(request: Request, note: str) -> None:
    services = _services(request)
    task_id = services.worker.current_id
    if task_id is not None:
        await services.store.add_step(task_id, note)


def _require_control(request: Request, app: str = "terminal") -> None:
    control = _services(request).takeover
    if not control.held(app):
        raise HTTPException(status_code=409, detail=f"take over the {app} first")
    control.touch(app)


@router.get("/api/terminal", dependencies=[Depends(require_owner), Depends(_terminal_on)])
async def terminal_screen(request: Request) -> dict[str, Any]:
    """The agent's terminal as text, and whether the owner has control."""
    return await _terminal(request, "screen", {})


@router.post(
    "/api/terminal/take",
    dependencies=[Depends(require_owner), Depends(_same_origin), Depends(_terminal_on)],
)
async def take_terminal(body: TakeBody, request: Request) -> dict[str, Any]:
    """Take control from the agent. Asks for the dashboard password again."""
    await _take(request, "terminal", body.password)
    return await _terminal(request, "screen", {})


async def _take(request: Request, app: str, password: str) -> None:
    result = _auth(request).login(password)
    if result is Login.LOCKED:
        raise HTTPException(status_code=429, detail="too many attempts, try again later")
    if result is Login.WRONG:
        await asyncio.sleep(1)
        raise HTTPException(status_code=401, detail="wrong password")
    control = _services(request).takeover
    if not control.held(app):
        control.take(app)
        await _log_owner(request, f"You took over the {app}")


async def _give(request: Request, app: str) -> None:
    if _services(request).takeover.give(app):
        await _log_owner(request, f"You handed the {app} back")


@router.post(
    "/api/terminal/give",
    dependencies=[Depends(require_owner), Depends(_same_origin), Depends(_terminal_on)],
)
async def give_terminal(request: Request) -> dict[str, Any]:
    """Hand control back to the agent."""
    await _give(request, "terminal")
    return await _terminal(request, "screen", {})


@router.post(
    "/api/terminal/type",
    dependencies=[Depends(require_owner), Depends(_same_origin), Depends(_terminal_on)],
)
async def type_in_terminal(body: TypeBody, request: Request) -> dict[str, Any]:
    """Type a line (what you type isn't logged: it may be a password)."""
    _require_control(request)
    return await _terminal(request, "type", {"text": body.text, "enter": body.enter})


@router.post(
    "/api/terminal/key",
    dependencies=[Depends(require_owner), Depends(_same_origin), Depends(_terminal_on)],
)
async def press_in_terminal(body: KeyBody, request: Request) -> dict[str, Any]:
    _require_control(request)
    if body.key not in KEYS:
        raise HTTPException(status_code=422, detail="unknown key")
    return await _terminal(request, "key", {"key": body.key})


# --- the browser: take-over and kept logins ---


class ScreenAction(BaseModel):
    op: Literal["click", "type", "key", "scroll", "goto", "back"]
    x: float = Field(default=0, ge=0, le=1)
    y: float = Field(default=0, ge=0, le=1)
    text: str = Field(default="", max_length=500)
    key: str = Field(default="", max_length=20)
    dy: int = Field(default=0, ge=-3000, le=3000)
    url: str = Field(default="", max_length=2000)


async def _browser(request: Request, op: str, args: dict[str, Any]) -> dict[str, Any]:
    try:
        result = await _services(request).hands.call(f"browser.{op}", args)
    except ToolError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return cast(dict[str, Any], result) if isinstance(result, dict) else {}


def _screen_state(request: Request, where: dict[str, Any]) -> dict[str, Any]:
    return {
        "url": str(where.get("url", ""))[:2000],
        "yours": _services(request).takeover.held("browser"),
    }


def _browser_on(request: Request) -> None:
    if "browser" not in _services(request).settings.deskline_apps:
        raise HTTPException(status_code=404, detail="the browser app is off")


@router.get("/api/screen", dependencies=[Depends(require_owner), Depends(_browser_on)])
async def screen_state(request: Request) -> dict[str, Any]:
    return {"yours": _services(request).takeover.held("browser")}


@router.get("/api/screen/now.jpg", dependencies=[Depends(require_owner), Depends(_browser_on)])
async def screen_now(request: Request) -> Response:
    """A fresh picture of the agent's browser, for take-over."""
    jpeg = await _services(request).hands.frame()
    if jpeg is None:
        return Response(status_code=204)
    return Response(jpeg, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@router.post(
    "/api/screen/take",
    dependencies=[Depends(require_owner), Depends(_same_origin), Depends(_browser_on)],
)
async def take_screen(body: TakeBody, request: Request) -> dict[str, Any]:
    await _take(request, "browser", body.password)
    return _screen_state(request, await _browser(request, "where", {}))


@router.post(
    "/api/screen/give",
    dependencies=[Depends(require_owner), Depends(_same_origin), Depends(_browser_on)],
)
async def give_screen(request: Request) -> dict[str, Any]:
    await _give(request, "browser")
    return {"yours": False}


@router.post(
    "/api/screen/act",
    dependencies=[Depends(require_owner), Depends(_same_origin), Depends(_browser_on)],
)
async def act_on_screen(body: ScreenAction, request: Request) -> dict[str, Any]:
    """Click, type or press a key in the agent's browser (typing isn't logged)."""
    _require_control(request, "browser")
    args = {"x": body.x, "y": body.y, "text": body.text, "key": body.key, "dy": body.dy}
    args["url"] = body.url
    return _screen_state(request, await _browser(request, body.op, args))


@router.get("/api/logins", dependencies=[Depends(require_owner), Depends(_browser_on)])
async def logins(request: Request) -> dict[str, Any]:
    """Sites the browser stays logged in to between tasks."""
    return {"hosts": (await _browser(request, "logins", {})).get("hosts", [])}


@router.delete(
    "/api/logins",
    dependencies=[Depends(require_owner), Depends(_same_origin), Depends(_browser_on)],
)
async def forget_login(request: Request, host: str) -> dict[str, Any]:
    """Forget a site: its cookies are cleared, so the browser is logged out there."""
    return {"hosts": (await _browser(request, "forget", {"host": host[:253]})).get("hosts", [])}
