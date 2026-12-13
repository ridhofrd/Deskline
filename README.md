# Deskline

Call a phone number, tell it what you need done on your computer, hang up. Deskline does the work on its own sandboxed desktop and texts you the result.

Outside services stay at the edge, so any of them can be replaced without touching the core. Today voice and texts run on Twilio (**Conversation Relay** and SMS), and the thinking runs on any OpenAI-compatible model: a paid API, a free tier or a model on your own machine.

> **Status: early development.** Calls, security checks, the conversation, the task queue, a real browser worker and a live dashboard work. Calling from the dashboard is built and waits for its first test on a real Twilio account. Next: approvals for risky actions, shared folders, a terminal app, and taking over from the agent by hand. See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## How it works

```mermaid
flowchart LR
  You((You))

  subgraph Outside["Outside services, each swappable"]
    VOICE["Voice channel<br/><i>today: Twilio Conversation Relay</i>"]
    MSG["Notifier<br/><i>today: Twilio SMS</i>"]
    TUN["HTTPS tunnel<br/><i>today: Cloudflare Tunnel</i>"]
    LLM[("Language model<br/><i>any OpenAI-compatible API</i>")]
  end

  subgraph Machine["Your machine"]
    GW["Gateway<br/>checks every request"]
    FD["Front desk<br/>talks, replies in under a second"]
    Q[("Task store<br/>SQLite")]
    WK["Worker<br/>one task at a time"]
    BR["Browser on a virtual screen<br/>Playwright + Chromium"]
  end

  You -->|speaks| VOICE -->|text in, text out| TUN
  You -->|dashboard| TUN
  TUN --> GW --> FD
  FD -->|start, status, cancel| Q --> WK
  WK -->|one action per step| BR
  FD <--> LLM
  WK <--> LLM
  WK -->|result| MSG -->|text message| You
```

A call has two halves that never wait on each other. The **front desk** only talks: it agrees on the task, queues it and keeps the conversation going. The **worker** never speaks: it takes queued tasks one at a time, drives a real browser by reading each page as text and choosing one action per step, then reports the result. The dashboard watches the same task store live.

The core (front desk, task store, worker, dashboard) only ever sees **text in and text out**. It doesn't know which phone company, model or tunnel sits around it:

| Piece | Runs on today | Could also be | Swapping it means |
|---|---|---|---|
| Voice channel | Twilio Conversation Relay: Twilio does speech-to-text, the voice and turn-taking | another provider's audio stream, a browser microphone, a custom pendant, with self-hosted speech-to-text and voices | a new adapter for the call messages (see the architecture doc) |
| Notifier | Twilio SMS | another SMS provider, Telegram, email | one small class behind the existing `Notifier` interface |
| Language model | any OpenAI-compatible API: DeepSeek, OpenRouter, OpenAI, Ollama | any of these | three settings in `.env` |
| Browser | Playwright with Chromium | another browser engine, or a different kind of worker | a new class behind the existing `Executor` interface |
| HTTPS tunnel | Cloudflare Tunnel | ngrok, Tailscale Funnel, a reverse proxy on your own server | nothing in Deskline: point `PUBLIC_BASE_URL` at it |

We started with Twilio because Conversation Relay hands Deskline text rather than raw audio, which makes a natural, interruptible call possible from day one. Details, the security model and the build plan are in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## What works now
- Unknown numbers are rejected before the call is answered. Owners pass caller ID **and** a PIN, spoken or typed on the keypad, with the call ended after 3 wrong tries.
- Every request is checked for Twilio's signature, on both the webhook and the WebSocket.
- Replies are streamed token by token, so speech starts quickly. When you interrupt, the agent remembers only what you actually heard.
- The agent can start, check and cancel tasks. The task queue is stored in SQLite and survives restarts.
- **A real browser worker**: it reads each page as text, picks one action at a time (open, click, type, choose, scroll, back, screenshot) and reports a result. Every step is logged.
- Worker safety: no local files or home-network addresses, never fills password or card fields, and treats page text as untrusted.
- **Approvals**: every action has a risk level. Following links, scrolling and searching run on their own. Filling in forms, and anything that submits, buys, sends, posts, deletes or logs in, pauses the task and asks you on the dashboard, with the exact action spelled out. Waiting doesn't count against the task's time limit; no answer in 10 minutes counts as no.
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
3. To open it on your phone, put the server behind an HTTPS tunnel (next section) and open that URL. With Cloudflare, use a named tunnel: quick tunnels (`trycloudflare.com`) hold back the live updates the dashboard relies on.

### Take real calls
1. Upgrade your Twilio account. Conversation Relay isn't available on free trials.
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
- Only turn on `DEMO_MODE` while you want other people to try it. Demo callers can chat but can't start tasks.
- The server binds to localhost; reach it only through a tunnel.
- Make only `/twiml` and `/relay` public (Twilio needs them) and keep the dashboard on a private network, e.g. Tailscale Serve. With Cloudflare Tunnel, add `path: ^/(twiml|relay)$` to the public hostname's ingress rule so every other path returns 404.
- The dashboard is off without a 12+ character password. Sessions are signed cookies (HttpOnly, SameSite=Strict, Secure over HTTPS) that expire after 7 days; 10 wrong passwords in 15 minutes lock sign-in for everyone until the window passes. Requests from other websites are refused, and the page only runs its own script.
- Dashboard calling uses access tokens that last an hour, can only place calls (not receive them) through your TwiML App, and are handed out only to a signed-in dashboard. The Twilio SDK is served by Deskline itself (see `src/deskline/static/vendor/`), and the page may connect only to Twilio's call-signalling, call-quality and sound hosts.

## License
MIT. See [LICENSE](LICENSE).
