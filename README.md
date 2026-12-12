# Handover

Call a phone number, tell it what you need done on your computer, hang up. Handover does the work on its own sandboxed desktop and texts you the result.

Built for the [Twilio Voice AI Hackathon](https://twilio.devpost.com/) (Track 1: The Voice AI Agent) with Twilio **Conversation Relay** and any OpenAI-compatible model (DeepSeek Flash by default).

> **Status: milestone 2 of 5.** Calls, security checks, the conversation, the task queue and a real browser worker work. Next: the live view on your phone. See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## What works now
- Unknown numbers are rejected before the call is answered. Owners pass caller ID **and** a PIN, spoken or typed on the keypad, with the call ended after 3 wrong tries.
- Every request is checked for Twilio's signature, on both the webhook and the WebSocket.
- Replies are streamed token by token, so speech starts quickly. When you interrupt, the agent remembers only what you actually heard.
- The agent can start, check and cancel tasks. The task queue is stored in SQLite and survives restarts.
- **A real browser worker**: it reads each page as text, picks one action at a time (open, click, type, choose, scroll, back, screenshot) and reports a result. Every step is logged.
- Worker safety: no local files or home-network addresses, never fills password or card fields, treats page text as untrusted, and stops before paying, sending, deleting or logging in.
- An SMS is sent when a task finishes.
- A text chat mode for working on the persona without paying for calls.

## Setup

Requires [uv](https://docs.astral.sh/uv/).

```bash
uv sync
cp .env.example .env      # then fill it in; on Linux: chmod 600 .env
```

### Try it by typing (no Twilio needed)
Only the `LLM_*` settings are required. A browser window opens when the agent works.
```bash
uv run handover-task "find the cheapest flight from Jakarta to Bali next Friday"   # one task
uv run handover-chat                                                               # talk to it
```

### Take real calls
1. Upgrade your Twilio account. Conversation Relay isn't available on free trials; hackathon participants can request a $25 promo code.
2. Start the server: `uv run handover` (it listens on `127.0.0.1:8000`).
3. Expose it over HTTPS, e.g. `ngrok http 8000`, and put that URL in `PUBLIC_BASE_URL`.
4. In the Twilio Console, set your number's **A call comes in** webhook to `POST https://<your-url>/twiml`.
5. Call the number from a phone listed in `OWNER_NUMBERS`.

### Run it on the laptop (CachyOS / Arch)
`sudo bash deploy/install.sh` sets Handover up as a system service: a locked-down `handover` user with its own home, a virtual screen (Xvfb) for the browser, and systemd sandboxing. Read the script first; it hasn't been run on CachyOS yet.

## Development
```bash
uv run pytest            # tests use a fake model: no API calls, no cost
uv run ruff check .
uv run pyright
```

## Security notes
- Keep `VERIFY_TWILIO_SIGNATURE=true` everywhere except local tests.
- Set `OWNER_PIN`: caller ID alone can be faked.
- Only turn on `DEMO_MODE` while judges need access. Demo callers can chat but can't start tasks.
- The server binds to localhost; reach it only through a tunnel.

## License
MIT. See [LICENSE](LICENSE).
