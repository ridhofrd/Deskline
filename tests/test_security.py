from __future__ import annotations

from pathlib import Path

from pydantic import SecretStr

from handover.config import Settings
from handover.security import (
    Access,
    caller_access,
    digits_from_speech,
    pin_matches,
    signature_is_valid,
)
from tests.conftest import OWNER, STRANGER, make_settings, sign


def test_digits_from_speech() -> None:
    assert digits_from_speech("four eight two one") == "4821"
    assert digits_from_speech("4-8-2-1.") == "4821"
    assert digits_from_speech("It's 48, 21") == "4821"
    assert digits_from_speech("hello there") == ""


def test_pin(settings: Settings, tmp_path: Path) -> None:
    assert pin_matches("4821", settings)
    assert not pin_matches("4820", settings)
    assert not pin_matches("", settings)
    no_pin = make_settings(tmp_path, owner_pin=SecretStr(""))
    assert not pin_matches("", no_pin), "an empty PIN must never match"


def test_caller_access(settings: Settings, tmp_path: Path) -> None:
    assert caller_access(OWNER, settings) is Access.OWNER
    assert caller_access(STRANGER, settings) is Access.DENIED
    demo = make_settings(tmp_path, demo_mode=True)
    assert caller_access(STRANGER, demo) is Access.DEMO
    assert caller_access(OWNER, demo) is Access.OWNER


def test_signature(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, verify_twilio_signature=True)
    url = "https://handover.example/twiml"
    params = {"From": OWNER, "CallSid": "CA123"}
    good = sign(url, params)
    assert signature_is_valid(settings, url, params, good)
    assert not signature_is_valid(settings, url, {**params, "From": STRANGER}, good)
    assert not signature_is_valid(settings, url, params, None)
