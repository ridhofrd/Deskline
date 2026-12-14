# Deskline

Call a phone number, tell it what you need done on your computer, hang up. Deskline does the work on its own sandboxed desktop and texts you the result.

Outside services stay at the edge, so any of them can be replaced without touching the core. Today voice and texts run on Twilio (**Conversation Relay** and SMS), and the thinking runs on any OpenAI-compatible model: a paid API, a free tier or a model on your own machine.

> **Status: early development.** Calls, security checks, the conversation, the task queue, a real browser worker and a live dashboard work. Calling from the dashboard is built and waits for its first test on a real Twilio account. Approvals for risky actions work too. Next: isolating the agent's tools from Deskline's keys, push notifications, shared folders, sending files to and from your phone, a terminal, and taking over from the agent by hand. See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## How it works

### The whole system
```mermaid
flowchart LR
  You((You))

  subgraph Outside["Outside services, each swappable"]
    VOICE["Voice channel<br/><i>today: Twilio Conversation Relay</i>"]
    NOTE["Notifiers<br/><i>Twilio SMS and ntfy push</i>"]
    TUN["Public tunnel<br/><i>today: Cloudflare Tunnel</i>"]
    LLM[("Language model<br/><i>any OpenAI-compatible API</i>")]
  end

  subgraph Machine["Your computer"]
    subgraph Brain["Brain: holds the keys"]
      GW["Gateway<br/>checks every request"]
      FD["Front desk<br/>talks, replies in under a second"]
      Q[("Task store<br/>SQLite")]
      WK["Worker<br/>decides one action at a time"]
      AP{"Approval rules"}
    end
    subgraph Hands["Hands: no secrets"]
      BR["Browser on a virtual screen"]
      FS["Shared folders"]:::planned
      TM["Terminal"]:::planned
    end
  end

  You -->|speaks| VOICE -->|text in, text out| TUN --> GW
  You -->|dashboard over your private network| GW
  GW --> FD -->|start, status, cancel| Q --> WK
  FD <--> LLM
  WK <--> LLM
  WK --> AP -->|allowed actions| BR & FS & TM
  AP -.->|"needs your OK"| NOTE
  WK -->|result| NOTE -->|message| You

  classDef planned stroke-dasharray: 5 5
```
Dashed boxes are planned (see the [build plan](docs/ARCHITECTURE.md#9-build-order)).

A call has two halves that never wait on each other. The **front desk** only talks: it agrees on the task, queues it and keeps the conversation going. The **worker** never speaks: it takes queued tasks one at a time, reads the screen as text, asks the model for exactly one action, checks the action against the approval rules, carries it out and repeats. The dashboard watches the same task store live.

### One task, from call to result
```mermaid
sequenceDiagram
  actor You
  participant T as Twilio
  participant FD as Front desk
  participant WK as Worker
  participant B as Browser
  participant D as Dashboard

  You->>T: call the number
  T->>FD: signed request, caller ID and PIN checked
  You->>FD: "Find a kettle under $15 and order it"
  FD-->>You: "On it. I'll ask before I buy anything."
  FD->>WK: queue the task
  loop one action per step
    WK->>B: read the page as text
    WK->>B: search, open, click
  end
  WK->>D: "Click 'Place order' on shop.example?"
  D-->>You: notice on your phone
  You->>D: Approve
  WK->>B: click "Place order"
  WK-->>You: text message with the result
```

### What needs your OK
```mermaid
flowchart TD
  A["The model picks an action"] --> C{"How risky?"}
  C -->|"Read: open a page, follow a link, scroll, search"| RUN["Runs on its own"]
  C -->|"Change: fill in a form field"| ASK
  C -->|"Send: submit, buy, send, post, delete, log in"| ASK
  C -->|"Password or card field"| NO["Always refused"]
  ASK["Task pauses, you get a notice"] --> Y{"Your answer"}
  Y -->|Approve| RUN
  Y -->|"Decline, or no answer in 10 min"| SKIP["Not done; the model is told to find another way or stop"]
```
Once a task has read your private files, even opening a web page needs your OK, so a malicious page can't carry your data out.

### What the internet can reach
```mermaid
flowchart LR
  Internet((Internet)) -->|"/twiml and /relay only"| CF["Cloudflare Tunnel"]
  Internet -.->|"anything else: 404"| CF
  CF --> GW["Deskline gateway<br/>127.0.0.1:8000"]
  Phone(("Your phone<br/>on Tailscale")) -->|"dashboard"| TS["Tailscale Serve<br/>your devices only"] --> GW
  GW --> SIG{"Twilio signature,<br/>caller ID, PIN"}
  GW --> PW{"Dashboard password,<br/>signed cookie"}
```
Only Twilio needs to reach Deskline from the internet, so only its two paths are public, and both reject anything without Twilio's signature. The dashboard, with its live screen and stop button, is on your private network only.

### Brain and hands: where prompt injection lands
```mermaid
flowchart LR
  subgraph B["Brain · user deskline"]
    K[".env: keys, PIN, password"]
    DB[("Task history")]
    L["Model calls and approval rules"]
  end
  subgraph H["Hands · user deskline-agent"]
    BR["Browser"]
    FS["Shared folders only"]
    TM["Terminal"]
  end
  L -->|"one action at a time<br/>(private local socket)"| H
  H -->|"text and screenshots,<br/>treated as untrusted"| L
  H -.-x|"no access"| K
  H -.-x|"no access"| DB
```
Web pages, files and command output are where an attack would come from, so the tools that touch them run as a separate user with no keys, no task history and only the folders you share. The installer sets this up; during development both halves run in one process.

### No lock-in
The core only ever sees **text in and text out**. It doesn't know which phone company, model or tunnel sits around it:

| Piece | Runs on today | Could also be | Swapping it means |
|---|---|---|---|
| Voice channel | Twilio Conversation Relay: Twilio does speech-to-text, the voice and turn-taking | another provider's audio stream, a browser microphone, a custom pendant, with self-hosted speech-to-text and voices | a new adapter for the call messages (see the architecture doc) |
| Notifier | Twilio SMS, ntfy push | another SMS provider, Telegram, email | one small class behind the existing `Notifier` interface |
| Language model | any OpenAI-compatible API: DeepSeek, OpenRouter, OpenAI, Ollama | any of these | three settings in `.env` |
| Browser | Playwright with Chromium | another browser engine, or a different kind of worker | a new class behind the existing `Executor` interface |
| Public tunnel | Cloudflare Tunnel | ngrok, Tailscale Funnel, a reverse proxy on your own server | nothing in Deskline: point `PUBLIC_BASE_URL` at it |

We started with Twilio because Conversation Relay hands Deskline text rather than raw audio, which makes a natural, interruptible call possible from day one. The full design, the security model and the build plan are in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## What works now
- Unknown numbers are rejected before the call is answered. Owners pass caller ID **and** a PIN, spoken or typed on the keypad, with the call ended after 3 wrong tries.
- Every request is checked for Twilio's signature, on both the webhook and the WebSocket.
- Replies are streamed token by token, so speech starts quickly. When you interrupt, the agent remembers only what you actually heard.
- The agent can start, check and cancel tasks. The task queue is stored in SQLite and survives restarts.
- **A real browser worker**: it reads each page as text, picks one action at a time (open, click, type, choose, scroll, back, screenshot) and reports a result. Every step is logged.
- Worker safety: no local files or home-network addresses, never fills password or card fields, and treats page text as untrusted.
- **Approvals**: every action has a risk level. Following links, scrolling and searching run on their own. Filling in forms, and anything that submits, buys, sends, posts, deletes or logs in, pauses the task and asks you on the dashboard, with the exact action spelled out. Waiting doesn't count against the task's time limit; no answer in 10 minutes counts as no.
- An SMS is sent when a task finishes. **Push notices** through [ntfy](https://ntfy.sh) tell your phone when a task needs your OK or is done. They say only "Task 4 needs your OK", never what the task is, because they pass through a public server.
- **Your history, your call**: tasks, their logs and approvals are deleted after `KEEP_HISTORY_DAYS` (30 by default, 0 keeps them), and any task can be deleted from the dashboard. Screenshots are never stored.
- **A live dashboard for your phone**: the agent's screen as it works, every step, the result, a stop button and a box to send new tasks. Behind a password, with screenshots taken only while someone is watching.
- **Call from the dashboard**: a Call button talks to the agent through your browser's microphone, no phone needed (Twilio Voice JavaScript SDK).
- **Shared folders**: the agent can list, read (PDFs too), search, sort, write and delete files, but only in folders you list in `SHARES`. Deleting and overwriting move the old copy to a trash folder, and every change asks first.
- **Files to and from your phone**: the dashboard's Files card downloads anything in `To phone` and uploads into `From phone`. Say "send me the Kettle Shop invoice" and the agent copies it into `To phone`, then the done notice says how many files are waiting (never their names).
- **Pick the apps for each task**: Browser, Files, Terminal or any mix, from the dashboard or by saying it on the call ("in my Work folder"). The model only gets the tools of the apps you picked.
- **A terminal**: the agent works in a bash shell as its own user, with links to your shared folders. Simple read-only commands (`ls`, `cat`, `grep`, `find`, `du` and a few more, joined with `|`) run on their own; every other command is shown to you word for word and runs only after your OK.
- **Take over the terminal**: open it on the dashboard, enter your password again, and type into the same shell the agent uses. The agent waits until you hand it back (or you've been idle for 10 minutes).
- **Take over the browser, log in yourself**: tap the live screen to click, type, scroll or open an address. When a site needs a login, the agent asks you to log in and waits; it never types or sees the password. Sites you logged in to stay logged in (with a **Forget** button); every other site's cookies are cleared after each task.
- **Approve from a call**: ask "what needs my OK?" and it reads the action out. Say no to decline; to approve, press 1 on the keypad (a spoken yes is never enough). It can also call you when something needs your OK (`CALL_FOR_APPROVALS`).
- **Your own tools through MCP**: list MCP servers in `mcp.json` (see `mcp.example.json`); each one becomes an app. Tools that say they only read run freely; others ask first, and you can override any tool's risk.
- **Daily limits**: `MAX_TASKS_PER_DAY` and `MAX_MODEL_CALLS_PER_DAY` stop a runaway loop from running up a bill.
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

### Get notices on your phone (ntfy)
1. Install the ntfy app (Android or iOS).
2. Make a random topic, `openssl rand -hex 16`, and put it in `NTFY_TOPIC` in `.env`. Anyone who knows the topic can read your notices, so treat it like a password.
3. In the app, subscribe to that topic on `ntfy.sh`. Set `DASHBOARD_URL` to your dashboard's private address so tapping a notice opens it.

### Share folders with the agent
1. List them in `.env`: `SHARES=Work=/home/you/Work:rw;Photos=/home/you/Pictures:ro`. Names are letters, digits, `-` and `_`.
2. Rerun `sudo bash deploy/install.sh`. It mounts each folder into the agent's sandbox and grants access with ACLs; your home folder itself stays closed to the agent.
3. `To phone` and `From phone` live in `TRANSFER_DIR` (`~/Deskline` by default after install).

Want the files on your phone without opening the dashboard? Point [Syncthing](https://syncthing.net) at `TRANSFER_DIR/to-phone` and `TRANSFER_DIR/from-phone` and pair it with the Syncthing app. Deskline doesn't need to know about it.

### Take real calls
1. Upgrade your Twilio account. Conversation Relay isn't available on free trials.
2. Start the server: `uv run deskline` (it listens on `127.0.0.1:8000`).
3. Expose it over HTTPS (Cloudflare Tunnel, ngrok, …) and put that URL in `PUBLIC_BASE_URL`. See *What the internet can reach* above for which paths to make public.
4. In the Twilio Console, set your number's **A call comes in** webhook to `POST https://<your-url>/twiml`.
5. Call the number from a phone listed in `OWNER_NUMBERS`.

### Call from the dashboard (no phone needed)
Needs the Twilio setup above, plus:
1. In the Twilio Console, create an **API key** (Account > API keys & tokens > Create API key, type Standard). Put its SID (`SK...`) in `TWILIO_API_KEY_SID` and its secret in `TWILIO_API_KEY_SECRET`. The secret is shown only once.
2. Create a **TwiML App** (Voice > TwiML Apps > Create) with the Voice request URL `POST https://<your-url>/twiml`. Put its SID (`AP...`) in `TWILIO_TWIML_APP_SID`.
3. Restart Deskline, open the dashboard through your HTTPS URL (browsers only allow the microphone on HTTPS or localhost), and press **Call**.

Calls from the dashboard count as the owner and skip the PIN, because you already signed in with the dashboard password.

### Run it on the laptop (CachyOS / Arch)
`deploy/install.sh` sets Deskline up as system services, split into the brain and the hands (see *Brain and hands* above). Read it first: it's commented step by step. Then:

```bash
sudo bash deploy/install.sh      # stop `uv run deskline` and any cloudflared you started by hand first
```

It creates two users with no login (`deskline` for the brain, `deskline-agent` for the hands), puts the app in `/opt/deskline`, your `.env` in `/etc/deskline/` (readable only by the brain), adds a firewall rule that keeps the agent user off localhost and your networks, and starts five services: the firewall rule, the virtual screen, the hands, Deskline and, if `~/.cloudflared/config.yml` exists, the tunnel. It finishes by checking itself, including that the agent user can't read your keys or reach Deskline's port. Run it again to upgrade; `deploy/uninstall.sh` removes it (add `--purge` to delete the data too).

Logs: `journalctl -u deskline -u deskline-hands -f`.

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
