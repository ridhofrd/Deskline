"""The gateway: the only part of Deskline exposed to the internet."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from xml.etree import ElementTree as ET

from fastapi import FastAPI, Request, Response, WebSocket, WebSocketDisconnect
from openai import AsyncOpenAI
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from deskline import dashboard
from deskline.agent import make_executor, make_hands
from deskline.auth import DashboardAuth
from deskline.call import CallSession
from deskline.config import Settings, get_settings
from deskline.frontdesk import FrontDesk, make_llm
from deskline.live import LiveFeed
from deskline.notify import Notifier, make_notifier
from deskline.security import Access, caller_access, needs_pin, signature_is_valid
from deskline.services import Services
from deskline.takeover import TakeOver
from deskline.tasks import TaskStore, keep_history
from deskline.worker import Executor, Worker, stop

log = logging.getLogger(__name__)

# The dashboard shows text that came from web pages, so the browser is told to run only
# our own scripts (the Twilio Voice SDK is served from here too) and to connect nowhere
# except here and the Twilio hosts that browser calling needs: call signalling, call-quality
# reports, and the SDK's ring and hang-up sounds. Call audio itself is WebRTC, which this
# policy doesn't cover.
TWILIO_SOUNDS = "https://sdk.twilio.com"
TWILIO_VOICE_HOSTS = f"wss://voice-js.roaming.twilio.com https://eventgw.twilio.com {TWILIO_SOUNDS}"
SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; img-src 'self' blob:; "
        f"media-src 'self' blob: {TWILIO_SOUNDS}; style-src 'self'; "
        f"script-src 'self'; connect-src 'self' {TWILIO_VOICE_HOSTS}; "
        "frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
    ),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
}


class SecurityHeaders:
    """Adds SECURITY_HEADERS to every HTTP response (plain ASGI, so streams aren't buffered)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in SECURITY_HEADERS.items():
                    # A route may set a stricter one (downloads use a sandbox policy).
                    headers.setdefault(name, value)
            await send(message)

        await self.app(scope, receive, send_with_headers)


def twiml_reject() -> str:
    return '<?xml version="1.0" encoding="UTF-8"?><Response><Reject/></Response>'


def twiml_relay(settings: Settings, access: Access, caller: str = "") -> str:
    if access is Access.OWNER and needs_pin(caller, settings):
        greeting = f"Hi, it's {settings.agent_name}. Please say or key in your PIN."
    elif access is Access.OWNER:
        greeting = f"Hi, it's {settings.agent_name}. What should I work on?"
    else:
        greeting = (
            f"Hi, I'm {settings.agent_name}, an assistant that operates a computer for its owner. "
            "You're in demo mode. Ask me what I can do."
        )
    attrs = {
        "url": settings.relay_ws_url,
        "welcomeGreeting": greeting,
        "language": settings.voice_language,
        "interruptible": "any",
        "dtmfDetection": "true",
    }
    if settings.tts_voice:
        attrs["voice"] = settings.tts_voice
    response = ET.Element("Response")
    connect = ET.SubElement(response, "Connect")
    ET.SubElement(connect, "ConversationRelay", attrs)
    return '<?xml version="1.0" encoding="UTF-8"?>' + ET.tostring(response, encoding="unicode")


def create_app(
    settings: Settings | None = None,
    *,
    executor: Executor | None = None,
    notifier: Notifier | None = None,
    llm: AsyncOpenAI | None = None,
    takeover: TakeOver | None = None,
) -> FastAPI:
    cfg = settings or get_settings()
    feed = LiveFeed()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
        store = TaskStore(cfg.db_path)
        store.add_listener(feed.on_store)
        client = llm or make_llm(cfg)
        hands = make_hands(cfg)
        control = takeover or TakeOver()
        runner = executor or make_executor(cfg, client, hands, frames=feed, takeover=control)
        reports = notifier or make_notifier(cfg)
        worker = Worker(
            store,
            runner,
            reports,
            approval_timeout=cfg.approval_timeout_seconds,
            takeover=control,
        )
        background = [asyncio.create_task(worker.run_forever(), name="worker")]
        if cfg.keep_history_days:
            history = keep_history(store, cfg.keep_history_days)
            background.append(asyncio.create_task(history, name="keep-history"))
        app.state.services = Services(cfg, store, client, worker, hands, control)
        log.info("Deskline ready; Twilio webhook: %s/twiml", cfg.public_base_url)
        if app.state.auth.enabled:
            log.info("dashboard: %s/", cfg.public_base_url)
        try:
            yield
        finally:
            for job in background:
                await stop(job)
            await runner.aclose()
            await hands.aclose()  # usually already closed by the runner; closing twice is fine
            await reports.aclose()
            await store.aclose()

    app = FastAPI(
        title="Deskline", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None
    )
    app.state.feed = feed
    app.state.auth = DashboardAuth(cfg)
    app.include_router(dashboard.router)
    app.add_middleware(SecurityHeaders)

    @app.get("/health")
    async def health() -> dict[str, str]:  # pyright: ignore[reportUnusedFunction]
        return {"status": "ok"}

    @app.post("/twiml")
    async def twiml(request: Request) -> Response:  # pyright: ignore[reportUnusedFunction]
        form = {k: str(v) for k, v in (await request.form()).items()}
        url = f"{cfg.public_base_url}/twiml"
        if not signature_is_valid(cfg, url, form, request.headers.get("X-Twilio-Signature")):
            log.warning("rejected /twiml request with a bad signature")
            return Response(status_code=403)
        caller = form.get("From", "")
        access = caller_access(caller, cfg)
        body = twiml_reject() if access is Access.DENIED else twiml_relay(cfg, access, caller)
        return Response(content=body, media_type="application/xml")

    @app.websocket("/relay")
    async def relay(ws: WebSocket) -> None:  # pyright: ignore[reportUnusedFunction]
        services: Services = ws.app.state.services
        if not signature_is_valid(cfg, cfg.relay_ws_url, {}, ws.headers.get("X-Twilio-Signature")):
            log.warning("rejected /relay WebSocket with a bad signature")
            await ws.close(code=1008)
            return
        await ws.accept()

        def make_desk(caller: str, owner: bool) -> FrontDesk:
            return FrontDesk(
                settings=cfg,
                store=services.store,
                llm=services.llm,
                caller=caller,
                owner=owner,
                cancel_running=services.worker.cancel_current,
            )

        session = CallSession(cfg, ws.send_text, make_desk, lambda c: caller_access(c, cfg))
        try:
            while True:
                await session.handle(await ws.receive_text())
        except WebSocketDisconnect:
            pass
        finally:
            await session.close()

    return app
