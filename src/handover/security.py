"""Twilio request signatures, caller access and the PIN check."""

from __future__ import annotations

import hmac
from collections.abc import Mapping
from enum import StrEnum

from twilio.request_validator import RequestValidator

from handover.config import Settings


class Access(StrEnum):
    OWNER = "owner"
    DEMO = "demo"
    DENIED = "denied"


def caller_access(caller: str, settings: Settings) -> Access:
    """Decide what a caller may do, from their caller ID.

    Caller ID can be spoofed, so owners must also pass the PIN when one is set.
    """
    if caller in settings.owner_numbers:
        return Access.OWNER
    if settings.demo_mode:
        return Access.DEMO
    return Access.DENIED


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
