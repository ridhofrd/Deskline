"""The gateway: the only part of Handover exposed to the internet."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from xml.etree import ElementTree as ET

from fastapi import FastAPI, Request, Response, WebSocket, WebSocketDisconnect
from openai import AsyncOpenAI

from handover.browser import make_executor
from handover.call import CallSession
from handover.config import Settings, get_settings
from handover.frontdesk import FrontDesk, make_llm
from handover.notify import Notifier, make_notifier
from handover.security import Access, caller_access, signature_is_valid
from handover.tasks import TaskStore
from handover.worker import Executor, Worker, stop

log = logging.getLogger(__name__)


@dataclass
class Services:
    settings: Settings
    store: TaskStore
    llm: AsyncOpenAI
    worker: Worker


def twiml_reject() -> str:
    return '<?xml version="1.0" encoding="UTF-8"?><Response><Reject/></Response>'


def twiml_relay(settings: Settings, access: Access) -> str:
    if access is Access.OWNER and settings.owner_pin.get_secret_value():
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
) -> FastAPI:
    cfg = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
        store = TaskStore(cfg.db_path)
        client = llm or make_llm(cfg)
        runner = executor or make_executor(cfg, client)
        worker = Worker(store, runner, notifier or make_notifier(cfg))
        worker_task = asyncio.create_task(worker.run_forever(), name="worker")
        app.state.services = Services(cfg, store, client, worker)
        log.info("Handover ready; Twilio webhook: %s/twiml", cfg.public_base_url)
        try:
            yield
        finally:
            await stop(worker_task)
            await runner.aclose()
            store.close()

    app = FastAPI(
        title="Handover", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None
    )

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
        access = caller_access(form.get("From", ""), cfg)
        body = twiml_reject() if access is Access.DENIED else twiml_relay(cfg, access)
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
