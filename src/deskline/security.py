"""Twilio request signatures, caller access and the PIN check."""

from __future__ import annotations

import hmac
from collections.abc import Mapping
from enum import StrEnum

from twilio.request_validator import RequestValidator

from deskline.config import Settings

# The identity in dashboard access tokens. Twilio reports calls from the dashboard as coming
# from "client:<identity>", and only this server can sign tokens for it (with the API key
# secret), after the owner has signed in with the dashboard password.
BROWSER_IDENTITY = "deskline_owner"
BROWSER_CALLER = f"client:{BROWSER_IDENTITY}"


class Access(StrEnum):
    OWNER = "owner"
    DEMO = "demo"
    DENIED = "denied"


def caller_access(caller: str, settings: Settings) -> Access:
    """Decide what a caller may do, from their caller ID.

    Caller ID can be spoofed, so owners must also pass the PIN when one is set.
    Calls from the dashboard are the owner's: the dashboard password already proved it.
    """
    if is_browser_caller(caller, settings):
        return Access.OWNER
    if caller in settings.owner_numbers:
        return Access.OWNER
    if settings.demo_mode:
        return Access.DEMO
    return Access.DENIED


def is_browser_caller(caller: str, settings: Settings) -> bool:
    """A call placed from the signed-in dashboard (only when browser calling is set up)."""
    return settings.browser_calling_ready and caller == BROWSER_CALLER


def needs_pin(caller: str, settings: Settings) -> bool:
    """Owners calling by phone say their PIN first; dashboard callers already signed in."""
    return bool(settings.owner_pin.get_secret_value()) and not is_browser_caller(caller, settings)


def signature_is_valid(
    settings: Settings, url: str, params: Mapping[str, str], signature: str | None
) -> bool:
    """Check X-Twilio-Signature. Always True when verification is turned off."""
    if not settings.verify_twilio_signature:
        return True
    if not signature:
        return False
    validator = RequestValidator(settings.twilio_auth_token.get_secret_value())
    valid: object = validator.validate(url, dict(params), signature)  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    return valid is True


_SPOKEN_DIGITS = {
    "zero": "0",
    "oh": "0",
    "o": "0",
    "one": "1",
    "two": "2",
    "to": "2",
    "too": "2",
    "three": "3",
    "four": "4",
    "for": "4",
    "five": "5",
    "six": "6",
    "seven": "7",
    "eight": "8",
    "nine": "9",
}


def digits_from_speech(text: str) -> str:
    """Turn "one two 3 four" or "1-2-3-4" into "1234"."""
    out: list[str] = []
    for raw in text.lower().replace("-", " ").replace(",", " ").replace(".", " ").split():
        if raw.isdigit():
            out.append(raw)
        elif raw in _SPOKEN_DIGITS:
            out.append(_SPOKEN_DIGITS[raw])
    return "".join(out)


def pin_matches(candidate: str, settings: Settings) -> bool:
    expected = settings.owner_pin.get_secret_value()
    return bool(expected) and hmac.compare_digest(candidate.encode(), expected.encode())
