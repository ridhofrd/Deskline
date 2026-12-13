"""Reports to the owner's phone.

Every report has two forms. The full text (results, what an approval is for) goes to
channels that stay between the owner and Deskline: SMS and the log. The short notice
("Task 4 needs your OK") carries no task text, so it can go through a public push service
such as ntfy.sh; channels like that only ever receive the notice.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Protocol

import httpx
from twilio.rest import Client

from deskline.config import Settings

log = logging.getLogger(__name__)

SMS_LIMIT = 1500  # Twilio allows 1600 characters; leave room.


class Notifier(Protocol):
    async def send(self, text: str, notice: str | None = None, *, urgent: bool = False) -> None:
        """Report to the owner. notice is the content-free form, None if there is none."""
        ...

    async def aclose(self) -> None: ...


class LogNotifier:
    """Used when nothing else is configured, e.g. in text-chat mode and tests."""

    def __init__(self) -> None:
        self.sent: list[str] = []
        self.notices: list[str] = []

    async def send(self, text: str, notice: str | None = None, *, urgent: bool = False) -> None:
        self.sent.append(text)
        if notice is not None:
            self.notices.append(notice)
        log.info("notify: %s", text)

    async def aclose(self) -> None:
        return None


class SmsNotifier:
    def __init__(self, settings: Settings) -> None:
        self._client = Client(
            settings.twilio_account_sid, settings.twilio_auth_token.get_secret_value()
        )
        self._from = settings.twilio_phone_number
        self._to = settings.notify_number

    async def send(self, text: str, notice: str | None = None, *, urgent: bool = False) -> None:
        body = text if len(text) <= SMS_LIMIT else text[: SMS_LIMIT - 1] + "…"
        try:
            await asyncio.to_thread(
                self._client.messages.create, to=self._to, from_=self._from, body=body
            )
        except Exception:
            # A failed report must never crash the worker; the result is still in the task store.
            log.exception("SMS to owner failed")

    async def aclose(self) -> None:
        return None


class NtfyNotifier:
    """Push notices through ntfy (https://ntfy.sh or your own server). Notices only."""

    def __init__(self, settings: Settings, client: httpx.AsyncClient | None = None) -> None:
        self._url = f"{settings.ntfy_server.rstrip('/')}/{settings.ntfy_topic.get_secret_value()}"
        self._click = settings.dashboard_url
        token = settings.ntfy_token.get_secret_value()
        self._auth = {"Authorization": f"Bearer {token}"} if token else {}
        self._client = client or httpx.AsyncClient(timeout=10)

    async def send(self, text: str, notice: str | None = None, *, urgent: bool = False) -> None:
        if notice is None:
            return
        headers = {"Title": "Deskline", "Priority": "high" if urgent else "default"}
        if self._click:
            headers["Click"] = self._click
        try:
            response = await self._client.post(
                self._url, content=notice.encode(), headers=headers | self._auth
            )
            response.raise_for_status()
        except httpx.HTTPError as exc:
            # Never log the URL: it contains the secret topic.
            log.warning("ntfy notice failed: %s", type(exc).__name__)

    async def aclose(self) -> None:
        await self._client.aclose()


class MultiNotifier:
    """Sends every report to several channels; one failing doesn't stop the others."""

    def __init__(self, channels: list[Notifier]) -> None:
        self.channels = channels

    async def send(self, text: str, notice: str | None = None, *, urgent: bool = False) -> None:
        await asyncio.gather(*(c.send(text, notice, urgent=urgent) for c in self.channels))

    async def aclose(self) -> None:
        for channel in self.channels:
            await channel.aclose()


def make_notifier(settings: Settings) -> Notifier:
    channels: list[Notifier] = []
    if settings.twilio_ready and settings.notify_number:
        channels.append(SmsNotifier(settings))
    else:
        log.warning("Twilio SMS not configured; results will only be logged")
    if settings.ntfy_topic.get_secret_value():
        # ntfy only gets notices, so the log keeps the full text.
        return MultiNotifier([LogNotifier(), *channels, NtfyNotifier(settings)])
    return channels[0] if channels else LogNotifier()
