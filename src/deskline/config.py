"""Settings, read from environment variables or a .env file."""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from deskline.files_hands import parse_shares

# A topic on a public ntfy server is the only thing keeping strangers from reading or
# sending notices, so it has to be long and random.
NTFY_TOPIC_RE = re.compile(r"[A-Za-z0-9_-]{24,64}")
# Every app Deskline knows; DESKLINE_APPS picks which are enabled.
KNOWN_APPS = ("browser", "files", "terminal")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # Twilio
    twilio_account_sid: str = ""
    twilio_auth_token: SecretStr = SecretStr("")
    twilio_phone_number: str = ""
    public_base_url: str = "http://localhost:8000"
    verify_twilio_signature: bool = True
    # Calling Deskline from the dashboard (browser calling). All three must be set:
    # an API key (SK...) and its secret, and a TwiML App (AP...) whose Voice URL is
    # <PUBLIC_BASE_URL>/twiml.
    twilio_api_key_sid: str = ""
    twilio_api_key_secret: SecretStr = SecretStr("")
    twilio_twiml_app_sid: str = ""

    # Access control
    owner_numbers: Annotated[frozenset[str], NoDecode] = frozenset()
    owner_pin: SecretStr = SecretStr("")
    notify_number: str = ""
    demo_mode: bool = False
    max_pin_attempts: int = 3
    # Password for the web dashboard (live screen, task log, stop button). The dashboard is
    # off unless this is set, and it must be at least 12 characters.
    dashboard_password: SecretStr = SecretStr("")

    # Language model (OpenAI-compatible)
    llm_base_url: str = "https://api.deepseek.com"
    llm_api_key: SecretStr = SecretStr("")
    llm_model: str = "deepseek-flash"
    # Upper limit per reply. The prompt keeps replies short; the headroom is for models that
    # reason before answering (that reasoning counts against this limit).
    llm_max_tokens: int = 1000
    # Extra JSON merged into every request, for provider-specific options.
    # DeepSeek thinks before answering by default, which leaves silence on a phone call,
    # so the default turns that off. Set LLM_EXTRA_BODY={} for providers that reject it.
    llm_extra_body: dict[str, Any] = {"thinking": {"type": "disabled"}}

    # Worker
    # "browser" operates a real browser; "placeholder" only pretends (for trying calls).
    worker_executor: Literal["browser", "placeholder"] = "browser"
    # Headless browsers get worse search results (bot detection), so the default is a normal
    # window. On a server, run under a virtual screen (Xvfb); with no screen at all it falls
    # back to headless.
    worker_headless: bool = False
    worker_max_steps: int = 25
    # Where the agent searches. Your search words are appended. (DuckDuckGo is blocked by
    # some Indonesian ISPs, so the default is Bing.)
    worker_search_url: str = "https://www.bing.com/search?q="
    # Optional path to a system Chromium/Chrome, e.g. /usr/bin/chromium on CachyOS.
    worker_browser_path: str = ""
    # Never let the agent reach localhost or your home network unless you mean to.
    worker_allow_private_hosts: bool = False
    # The hands (the browser, the files and the terminal) run in this process unless
    # this is set: then they run as a separate user (deskline-hands) and Deskline talks to
    # them over this Unix socket, e.g. /run/deskline/hands.sock. See docs/ARCHITECTURE.md.
    hands_socket: str = ""

    # Apps the agent may use. A task gets only the apps it asks for (Browser by default).
    deskline_apps: Annotated[frozenset[str], NoDecode] = frozenset(KNOWN_APPS)
    # Folders the agent may work in: "Name=/absolute/path:rw;Other=/path:ro". Changes in a
    # read-write folder still wait for your OK unless APPROVE_CHANGES is false.
    shares: str = ""
    # Where the to-phone and from-phone folders live (default: DATA_DIR/transfer).
    transfer_dir: Path | None = None
    # Largest file you can upload from the dashboard.
    upload_max_mb: int = 100
    # MCP servers the agent may use, as JSON (see docs/ARCHITECTURE.md). With the hands
    # installed as a service, the installer copies it to /etc/deskline-agent/mcp.json.
    mcp_config: Path | None = None

    # Answer approvals on a call: decline by voice, approve only with the keypad (press 1).
    phone_approvals: bool = True
    # Call NOTIFY_NUMBER (which must be one of OWNER_NUMBERS) when a task needs your OK,
    # at most once every 10 minutes. You still pass the PIN before hearing anything.
    call_for_approvals: bool = False

    # Daily limits (0: no limit). Tasks in the last 24 hours, and requests to the language
    # model per day, front desk and worker together.
    max_tasks_per_day: int = Field(default=0, ge=0)
    max_model_calls_per_day: int = Field(default=0, ge=0)

    # Approvals. Actions that send data out or can't be undone always wait for your OK.
    # Actions that change something you can undo (filling in a form field) wait too,
    # unless this is false.
    approve_changes: bool = True
    # How long a task waits for your answer before the action counts as declined.
    approval_timeout_seconds: float = 10 * 60

    # Push notices to your phone through ntfy (https://ntfy.sh): only short notices such as
    # "Task 4 needs your OK", never task text or results. The topic is like a password:
    # 24-64 letters, digits, - or _. Subscribe to it in the ntfy app.
    ntfy_topic: SecretStr = SecretStr("")
    ntfy_server: str = "https://ntfy.sh"
    ntfy_token: SecretStr = SecretStr("")  # only for ntfy servers that require a login
    # Your dashboard's address on your private network; tapping a notice opens it.
    dashboard_url: str = ""

    # History: tasks, their step logs and approvals are deleted after this many days.
    # 0 keeps them forever. Screenshots are never stored.
    keep_history_days: int = 30

    # Voice
    agent_name: str = "Deskline"
    voice_language: str = "en-US"
    tts_voice: str = ""

    # Storage
    data_dir: Path = Path("data")

    @field_validator("owner_numbers", mode="before")
    @classmethod
    def _split_numbers(cls, value: object) -> object:
        if isinstance(value, str):
            return frozenset(n.strip() for n in value.split(",") if n.strip())
        return value

    @field_validator("deskline_apps", mode="before")
    @classmethod
    def _split_apps(cls, value: object) -> object:
        if isinstance(value, str):
            return frozenset(a.strip().lower() for a in value.split(",") if a.strip())
        return value

    @field_validator("deskline_apps")
    @classmethod
    def _known_apps(cls, value: frozenset[str]) -> frozenset[str]:
        unknown = value - set(KNOWN_APPS)
        if unknown:
            raise ValueError(f"unknown apps in DESKLINE_APPS: {', '.join(sorted(unknown))}")
        return value

    @field_validator("shares")
    @classmethod
    def _check_shares(cls, value: str) -> str:
        parse_shares(value)  # raises ValueError with a readable message
        return value

    @field_validator("ntfy_topic")
    @classmethod
    def _check_topic(cls, value: SecretStr) -> SecretStr:
        topic = value.get_secret_value()
        if topic and not NTFY_TOPIC_RE.fullmatch(topic):
            raise ValueError("NTFY_TOPIC must be 24-64 letters, digits, - or _")
        return value

    @field_validator("keep_history_days")
    @classmethod
    def _check_days(cls, value: int) -> int:
        if value < 0:
            raise ValueError("KEEP_HISTORY_DAYS must be 0 (keep forever) or more")
        return value

    @field_validator("public_base_url")
    @classmethod
    def _strip_slash(cls, value: str) -> str:
        return value.rstrip("/")

    @property
    def relay_ws_url(self) -> str:
        """The WebSocket URL Twilio connects to for Conversation Relay."""
        base = self.public_base_url
        if base.startswith("https://"):
            return "wss://" + base.removeprefix("https://") + "/relay"
        return "ws://" + base.removeprefix("http://") + "/relay"

    @property
    def twilio_ready(self) -> bool:
        """Real Twilio credentials are set (not the placeholders from .env.example)."""
        sid = self.twilio_account_sid
        token = self.twilio_auth_token.get_secret_value()
        return (
            sid.startswith("AC")
            and "xxxx" not in sid
            and token not in ("", "change-me")
            and bool(self.twilio_phone_number)
        )

    @property
    def browser_calling_ready(self) -> bool:
        """The dashboard can place calls: real account, API key and TwiML App are set."""
        sid = self.twilio_account_sid
        return (
            sid.startswith("AC")
            and "xxxx" not in sid
            and self.twilio_api_key_sid.startswith("SK")
            and "xxxx" not in self.twilio_api_key_sid
            and bool(self.twilio_api_key_secret.get_secret_value())
            and self.twilio_twiml_app_sid.startswith("AP")
            and "xxxx" not in self.twilio_twiml_app_sid
        )

    @property
    def transfer_path(self) -> Path:
        return self.transfer_dir or self.data_dir / "transfer"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "deskline.sqlite3"


@lru_cache
def get_settings() -> Settings:
    return Settings()
