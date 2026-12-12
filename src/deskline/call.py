"""One phone call: PIN gate, then a streamed conversation with interruptions."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from enum import StrEnum

from deskline import relay_protocol as rp
from deskline.config import Settings
from deskline.frontdesk import FrontDesk
from deskline.security import Access, digits_from_speech, needs_pin, pin_matches

log = logging.getLogger(__name__)

type Send = Callable[[str], Awaitable[None]]
type MakeFrontDesk = Callable[[str, bool], FrontDesk]


class Phase(StrEnum):
    SETUP = "setup"
    PIN = "pin"
    TALKING = "talking"
    ENDED = "ended"


class CallSession:
    def __init__(
        self,
        settings: Settings,
        send: Send,
        make_front_desk: MakeFrontDesk,
        access_for: Callable[[str], Access],
    ) -> None:
        self._settings = settings
        self._send = send
        self._make_front_desk = make_front_desk
        self._access_for = access_for
        self.phase = Phase.SETUP
        self._desk: FrontDesk | None = None
        self._pin_attempts = 0
        self._dtmf = ""
        self._speaking: asyncio.Task[None] | None = None

    async def handle(self, raw: str) -> None:
        msg = rp.parse_incoming(raw)
        match msg:
            case rp.Setup():
                await self._on_setup(msg)
            case rp.Prompt() if msg.last:
                await self._on_speech(msg.voice_prompt)
            case rp.Dtmf():
                await self._on_digit(msg.digit)
            case rp.Interrupt():
                await self._on_interrupt(msg.utterance_until_interrupt)
            case rp.Error():
                log.warning("Conversation Relay error: %s", msg.description)
            case _:
                pass

    async def close(self) -> None:
        await self._stop_speaking()
        self.phase = Phase.ENDED

    # --- phases ---

    async def _on_setup(self, msg: rp.Setup) -> None:
        access = self._access_for(msg.caller)
        log.info("call %s from %s: %s", msg.call_sid, _mask(msg.caller), access)
        if access is Access.DENIED:
            await self._hang_up("caller not allowed")
            return
        owner = access is Access.OWNER
        self._desk = self._make_front_desk(msg.caller, owner)
        pin_first = owner and needs_pin(msg.caller, self._settings)
        self.phase = Phase.PIN if pin_first else Phase.TALKING

    async def _on_speech(self, text: str) -> None:
        text = text.strip()
        if not text:
            return
        if self.phase is Phase.PIN:
            await self._check_pin(digits_from_speech(text))
        elif self.phase is Phase.TALKING:
            await self._start_reply(text)

    async def _on_digit(self, digit: str) -> None:
        if self.phase is not Phase.PIN:
            return
        if digit == "#":
            attempt, self._dtmf = self._dtmf, ""
            await self._check_pin(attempt)
            return
        self._dtmf += digit
        if len(self._dtmf) >= len(self._settings.owner_pin.get_secret_value()):
            attempt, self._dtmf = self._dtmf, ""
            await self._check_pin(attempt)

    async def _check_pin(self, attempt: str) -> None:
        if pin_matches(attempt, self._settings):
            self.phase = Phase.TALKING
            await self._say("Thanks, you're in. What should I work on?")
            return
        self._pin_attempts += 1
        if self._pin_attempts >= self._settings.max_pin_attempts:
            log.warning("too many wrong PINs; ending call")
            await self._say("Sorry, that's not right. Goodbye.")
            await self._hang_up("too many wrong PINs")
            return
        await self._say("That didn't match. Please try your PIN again.")

    async def _on_interrupt(self, heard: str) -> None:
        await self._stop_speaking()
        if self._desk is not None:
            self._desk.interrupted(heard)

    # --- speaking ---

    async def _start_reply(self, text: str) -> None:
        await self._stop_speaking()
        self._speaking = asyncio.create_task(self._stream_reply(text))

    async def _stream_reply(self, text: str) -> None:
        assert self._desk is not None
        try:
            async for token in self._desk.reply(text):
                await self._send(rp.text_token(token, last=False))
            await self._send(rp.text_token("", last=True))
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("reply failed")
            await self._say("Sorry, I hit a problem on my side. Could you say that again?")

    async def _stop_speaking(self) -> None:
        task, self._speaking = self._speaking, None
        if task and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _say(self, text: str) -> None:
        await self._send(rp.text_token(text, last=True))

    async def _hang_up(self, reason: str) -> None:
        self.phase = Phase.ENDED
        await self._send(rp.end_session(reason))


def _mask(number: str) -> str:
    """Log only the last 4 digits of phone numbers."""
    if number.startswith("client:"):
        return "the dashboard"
    return f"…{number[-4:]}" if len(number) > 4 else "…"
