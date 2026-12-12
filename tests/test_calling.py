"""Calling Deskline from the dashboard: access tokens, who the caller is, and the page."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import jwt
from pydantic import SecretStr

from deskline.config import Settings
from deskline.security import (
    BROWSER_CALLER,
    BROWSER_IDENTITY,
    Access,
    caller_access,
    needs_pin,
)
from tests.conftest import OWNER, FakeLLM, text_turn
from tests.test_app import client_for as call_client
from tests.test_app import prompt, read_turn, setup_msg
from tests.test_dashboard import SITE, client_for, dash_settings, logged_in

ACCOUNT = "AC" + "1" * 32
API_KEY = "SK" + "2" * 32
API_SECRET = "api-key-secret-" + "s" * 32
TWIML_APP = "AP" + "3" * 32


def calling(tmp_path: Path, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "twilio_account_sid": ACCOUNT,
        "twilio_api_key_sid": API_KEY,
        "twilio_api_key_secret": SecretStr(API_SECRET),
        "twilio_twiml_app_sid": TWIML_APP,
    }
    values.update(overrides)
    return dash_settings(tmp_path, **values)


# --- settings and access ---


def test_calling_needs_every_setting_and_no_placeholders(tmp_path: Path) -> None:
    assert calling(tmp_path).browser_calling_ready
    assert not dash_settings(tmp_path).browser_calling_ready
    assert not calling(tmp_path, twilio_twiml_app_sid="").browser_calling_ready
    assert not calling(tmp_path, twilio_api_key_secret=SecretStr("")).browser_calling_ready
    assert not calling(tmp_path, twilio_api_key_sid="SKxxxxxxxx").browser_calling_ready
    assert not calling(tmp_path, twilio_account_sid="ACxxxxxxxx").browser_calling_ready


def test_dashboard_caller_is_the_owner_and_skips_the_pin(tmp_path: Path) -> None:
    on = calling(tmp_path)
    assert caller_access(BROWSER_CALLER, on) is Access.OWNER
    assert not needs_pin(BROWSER_CALLER, on)
    assert needs_pin(OWNER, on)  # phone callers still say the PIN
    assert caller_access("client:someone_else", on) is Access.DENIED


def test_dashboard_caller_is_a_stranger_while_calling_is_off(tmp_path: Path) -> None:
    off = dash_settings(tmp_path)
    assert caller_access(BROWSER_CALLER, off) is Access.DENIED


# --- the call itself ---


def test_twiml_greets_the_dashboard_caller_without_a_pin(tmp_path: Path) -> None:
    with call_client(calling(tmp_path), FakeLLM()) as client:
        r = client.post("/twiml", data={"From": BROWSER_CALLER})
    assert "ConversationRelay" in r.text
    assert "PIN" not in r.text and "What should I work on?" in r.text


def test_dashboard_call_talks_straight_away(tmp_path: Path) -> None:
    llm = FakeLLM(text_turn("Nothing is running right now."))
    with (
        call_client(calling(tmp_path), llm) as client,
        client.websocket_connect("/relay") as ws,
    ):
        ws.send_text(setup_msg(BROWSER_CALLER))
        ws.send_text(prompt("what are you doing?"))
        assert read_turn(ws) == "Nothing is running right now."


# --- access tokens ---


def test_voice_token_needs_a_session_and_the_same_site(tmp_path: Path) -> None:
    with client_for(calling(tmp_path)) as client:
        assert client.post("/api/voice-token").status_code == 401
        logged_in(client)
        evil = {"Origin": "https://evil.example"}
        assert client.post("/api/voice-token", headers=evil).status_code == 403


def test_voice_token_is_unavailable_until_set_up(tmp_path: Path) -> None:
    with client_for(dash_settings(tmp_path)) as client:
        logged_in(client)
        assert client.get("/api/me").json()["calling"] is False
        assert client.post("/api/voice-token").status_code == 503


def test_voice_token_can_only_call_out_as_the_owner(tmp_path: Path) -> None:
    with client_for(calling(tmp_path)) as client:
        logged_in(client)
        assert client.get("/api/me").json()["calling"] is True
        res = client.post("/api/voice-token", headers={"Origin": SITE})
        assert res.status_code == 200
        assert res.headers["cache-control"] == "no-store"
        token = res.json()["token"]
    claims: dict[str, Any] = jwt.decode(token, API_SECRET, algorithms=["HS256"])  # pyright: ignore[reportUnknownMemberType]
    assert claims["iss"] == API_KEY and claims["sub"] == ACCOUNT
    assert claims["exp"] - claims["nbf"] <= 3600
    voice = claims["grants"]["voice"]
    assert claims["grants"]["identity"] == BROWSER_IDENTITY
    assert voice["outgoing"]["application_sid"] == TWIML_APP
    assert "incoming" not in voice  # it can't receive calls


# --- the page ---


def test_page_may_load_the_sdk_and_reach_only_twilio_voice_hosts(tmp_path: Path) -> None:
    with client_for(calling(tmp_path)) as client:
        sdk = client.get("/static/twilio-voice.min.js")
        assert sdk.status_code == 200 and sdk.headers["content-type"].startswith("text/javascript")
        assert b"Twilio" in sdk.content[:2000]
        csp = client.get("/").headers["content-security-policy"]
    assert "script-src 'self';" in csp  # still no outside scripts
    connect = next(p for p in csp.split(";") if p.strip().startswith("connect-src")).split()
    assert connect[1:] == [
        "'self'",
        "wss://voice-js.roaming.twilio.com",
        "https://eventgw.twilio.com",
        "https://sdk.twilio.com",
    ]
