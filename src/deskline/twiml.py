"""The TwiML Deskline answers calls with: reject strangers, or connect Conversation Relay."""

from __future__ import annotations

from xml.etree import ElementTree as ET

from deskline.config import Settings
from deskline.security import Access, needs_pin


def twiml_reject() -> str:
    return '<?xml version="1.0" encoding="UTF-8"?><Response><Reject/></Response>'


def twiml_relay(
    settings: Settings, access: Access, caller: str = "", *, callback: bool = False
) -> str:
    if callback:
        greeting = (
            f"Hi, it's {settings.agent_name}. A task is waiting for your OK. "
            + ("Please say or key in your PIN." if needs_pin(caller, settings) else "")
        ).strip()
    elif access is Access.OWNER and needs_pin(caller, settings):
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
