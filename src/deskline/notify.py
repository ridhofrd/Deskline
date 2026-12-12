"""Reports to the owner's phone. SMS now; outbound callbacks come with approvals."""

from __future__ import annotations

import asyncio
import logging
from typing import Protocol

from twilio.rest import Client

from deskline.config import Settings

log = logging.getLogger(__name__)

SMS_LIMIT = 1500  # Twilio allows 1600 characters; leave room.


class Notifier(Protocol):
    async def send(self, text: str) -> None: ...


class LogNotifier:
    """Used when Twilio isn't configured, e.g. in text-chat mode and tests."""

    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send(self, text: str) -> None:
        self.sent.append(text)
        log.info("notify: %s", text)


class SmsNotifier:
    def __init__(self, settings: Settings) -> None:
        self._client = Client(
            settings.twilio_account_sid, settings.twilio_auth_token.get_secret_value()
        )
        self._from = settings.twilio_phone_number
        self._to = settings.notify_number

    async def send(self, text: str) -> None:
        body = text if len(text) <= SMS_LIMIT else text[: SMS_LIMIT - 1] + "…"
        try:
            await asyncio.to_thread(
                self._client.messages.create, to=self._to, from_=self._from, body=body
            )
        except Exception:
            # A failed report must never crash the worker; the result is still in the task store.
            log.exception("SMS to owner failed")


def make_notifier(settings: Settings) -> Notifier:
    if settings.twilio_account_sid and settings.notify_number and settings.twilio_phone_number:
        return SmsNotifier(settings)
    log.warning("Twilio SMS not configured; task reports will only be logged")
    return LogNotifier()
