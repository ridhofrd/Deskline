# Deskline

Call a phone number, tell it what you need done on your computer, hang up. Deskline does the work on its own sandboxed desktop and texts you the result.

Built for the [Twilio Voice AI Hackathon](https://twilio.devpost.com/) (Track 1: The Voice AI Agent) with Twilio **Conversation Relay** and any OpenAI-compatible model (DeepSeek Flash by default).

> **Status: milestone 3 of 5, in progress.** Calls, security checks, the conversation, the task queue, a real browser worker and a live dashboard work. Calling from the dashboard is built and waits for its first test on a real Twilio account. Next: approvals by phone. See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## What works now
- Unknown numbers are rejected before the call is answered. Owners pass caller ID **and** a PIN, spoken or typed on the keypad, with the call ended after 3 wrong tries.
- Every request is checked for Twilio's signature, on both the webhook and the WebSocket.
- Replies are streamed token by token, so speech starts quickly. When you interrupt, the agent remembers only what you actually heard.
- The agent can start, check and cancel tasks. The task queue is stored in SQLite and survives restarts.
- **A real browser worker**: it reads each page as text, picks one action at a time (open, click, type, choose, scroll, back, screenshot) and reports a result. Every step is logged.
- Worker safety: no local files or home-network addresses, never fills password or card fields, treats page text as untrusted, and stops before paying, sending, deleting or logging in.
- An SMS is sent when a task finishes.
- **A live dashboard for your phone**: the agent's screen as it works, every step, the result, a stop button and a box to send new tasks. Behind a password, with screenshots taken only while someone is watching.
- **Call from the dashboard**: a Call button talks to the agent through your browser's microphone, no phone needed (Twilio Voice JavaScript SDK).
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
uv run deskline-task "find the cheapest flight from Jakarta to Bali next Friday"   # one task
uv run deskline-chat                                                               # talk to it
```

### Watch it work (dashboard)
1. Set `DASHBOARD_PASSWORD` in `.env` (12+ characters).
2. Start the server: `uv run deskline`, then open http://localhost:8000 and sign in.
3. To open it on your phone, put the server behind an HTTPS tunnel (next section) and open that URL.

### Take real calls
1. Upgrade your Twilio account. Conversation Relay isn't available on free trials; hackathon participants can request a $25 promo code.
2. Start the server: `uv run deskline` (it listens on `127.0.0.1:8000`).
3. Expose it over HTTPS, e.g. `ngrok http 8000`, and put that URL in `PUBLIC_BASE_URL`.
4. In the Twilio Console, set your number's **A call comes in** webhook to `POST https://<your-url>/twiml`.
5. Call the number from a phone listed in `OWNER_NUMBERS`.

### Call from the dashboard (no phone needed)
Needs the Twilio setup above, plus:
1. In the Twilio Console, create an **API key** (Account > API keys & tokens > Create API key, type Standard). Put its SID (`SK...`) in `TWILIO_API_KEY_SID` and its secret in `TWILIO_API_KEY_SECRET`. The secret is shown only once.
2. Create a **TwiML App** (Voice > TwiML Apps > Create) with the Voice request URL `POST https://<your-url>/twiml`. Put its SID (`AP...`) in `TWILIO_TWIML_APP_SID`.
3. Restart Deskline, open the dashboard through your HTTPS URL (browsers only allow the microphone on HTTPS or localhost), and press **Call**.

Calls from the dashboard count as the owner and skip the PIN, because you already signed in with the dashboard password.

### Run it on the laptop (CachyOS / Arch)
`sudo bash deploy/install.sh` sets Deskline up as a system service: a locked-down `deskline` user with its own home, a virtual screen (Xvfb) for the browser, and systemd sandboxing. Read the script first; it hasn't been run on CachyOS yet.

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
- The dashboard is off without a 12+ character password. Sessions are signed cookies (HttpOnly, SameSite=Strict, Secure over HTTPS) that expire after 7 days; 10 wrong passwords in 15 minutes lock sign-in for everyone until the window passes. Requests from other websites are refused, and the page only runs its own script.
- Dashboard calling uses access tokens that last an hour, can only place calls (not receive them) through your TwiML App, and are handed out only to a signed-in dashboard. The Twilio SDK is served by Deskline itself (see `src/deskline/static/vendor/`), and the page may connect only to Twilio's call-signalling, call-quality and sound hosts.

## License
MIT. See [LICENSE](LICENSE).
