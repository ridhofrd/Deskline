# Deskline: architecture

Deskline is a computer-use agent that lives on a spare Linux laptop. You give it work with your voice over a phone call. It does the work on its own sandboxed desktop. Then it calls or texts you back with the result, or with a question when it needs your decision.

## 1. Goals and non-goals

**Goals**
- Start a task with a normal phone call, from any phone, without an app.
- Keep the call natural: replies start in under a second, and you can interrupt the agent.
- Long tasks run in the background, and the agent reports back by callback or SMS.
- A web page on the phone shows the agent's live screen, the task log and a stop button.
- Any model provider: DeepSeek, OpenAI, Anthropic, OpenRouter or a local Ollama. The provider is set in config, not in code.
- No lock-in to any outside service. Voice, messaging, the model and the tunnel stay at the edge, so each can be replaced without touching the core (section 6).
- A persona, and lessons the agent learns from its own mistakes.
- Safe enough to leave running at home for months.

**Non-goals for now**
- Controlling the owner's real desktop session or home folder. The agent only gets its own sandbox, plus folders the owner explicitly shares into it.
- Pendant firmware. The pendant is a later client of the same backend.

## 2. Components

```mermaid
flowchart LR
  subgraph Phone["Your phone"]
    CALL[Phone call]
    WEB[Web dashboard<br/>live screen, log, stop]
    SMS[SMS inbox]
  end

  subgraph Twilio
    NUM[Phone number]
    CR[Conversation Relay<br/>STT · TTS · turn-taking]
    MSG[Messaging API]
  end

  subgraph Laptop["Spare laptop · CachyOS"]
    GW[Gateway · FastAPI<br/>signature check, caller auth]
    FD[Front desk<br/>persona + fast LLM]
    Q[(Task store<br/>SQLite)]
    WK[Worker<br/>computer-use loop]
    MEM[(Lessons<br/>memory)]
    subgraph Sandbox["Sandbox user · Xvfb :99"]
      BR[Browser + apps]
    end
  end

  CALL --> NUM --> CR <-->|WebSocket, text| GW
  GW <--> FD
  FD -->|start_task, status, cancel| Q
  Q --> WK
  WK <-->|screenshots, page text, clicks, keys| BR
  WK <--> MEM
  WK -->|done / needs approval| MSG --> SMS
  WK -->|outbound callback| NUM
  WEB <-->|HTTPS + auth| GW
  LLM[(LLM providers<br/>OpenAI-compatible)] <--> FD
  LLM <--> WK
```

| Component | Job | Tech |
|---|---|---|
| **Gateway** | Checks Twilio signatures, authenticates callers and serves the TwiML, the WebSocket and the dashboard. Only `/twiml` and `/relay` are public; the dashboard is reachable only over the owner's private network. | FastAPI, uvicorn |
| **Front desk** | Talks with the caller. Keeps replies short and quick. Can start, check and cancel tasks, but never touches the computer. | OpenAI-compatible streaming client (DeepSeek by default) |
| **Task store** | Durable queue and history of tasks, so a restart doesn't lose work. | SQLite |
| **Worker** | Runs one task at a time in the sandbox: look, decide, act, repeat. Uses only the tools of the apps a task is allowed, and asks for approval before risky actions (section 7). | Playwright (page text) first, screenshots plus a vision model as fallback; tmux for the terminal |
| **Sandbox** | A separate Linux user with its own virtual X display. It holds none of your logins or keys, and sees only the folders you share with it. | Xvfb, a light window manager, Chromium |
| **Lessons** | After each task, writes down what went wrong and what worked. Relevant lessons are loaded into the next task's prompt. | SQLite (later: embeddings) |
| **Notifier** | SMS now. Outbound callback calls once approvals exist. | Twilio REST |

### Why the front desk and the worker are separate
A phone call needs an answer in under a second. A computer task takes minutes. If one loop did both, the caller would sit in silence. Instead, the front desk agrees on the task, hands it to the queue and keeps talking. It can answer "what are you doing right now?" by reading the task's progress notes. The worker never speaks; it reports through the notifier.

### Why a normal browser window, on a virtual screen
Search engines detect headless browsers and degrade their results: in testing, Bing answered a headless flight search with a WhatsApp link, and Google blocked it outright. A normal Chromium window gets real results. On the laptop there's no monitor, so the window is drawn on a virtual screen (Xvfb), which the phone live view can also show later. The default search engine is Bing, because DuckDuckGo is blocked by some Indonesian ISPs; change it with `WORKER_SEARCH_URL`.

## 3. Flow of a call

```mermaid
sequenceDiagram
  participant You
  participant Twilio
  participant GW as Gateway
  participant FD as Front desk
  participant WK as Worker

  You->>Twilio: Call the number
  Twilio->>GW: POST /twiml (signed)
  GW->>GW: Signature OK? Caller on allowlist?
  GW-->>Twilio: <Connect><ConversationRelay url=wss://…/relay>
  Twilio->>GW: WebSocket "setup" (signed)
  GW->>You: "Say or key in your PIN" (if PIN is set)
  You->>GW: PIN
  GW->>FD: Session unlocked
  You->>FD: "Find me the cheapest flight to Bali next Friday"
  FD->>WK: start_task(...)
  FD-->>You: "On it. I'll text you when I've got options."
  You->>Twilio: Hang up
  WK->>WK: Works in the sandbox
  WK->>You: SMS: "Done: three options, cheapest is …"
```

## 4. Security model

This program can operate a computer and runs on a public phone number. Treat it as an internet-facing service with a strong attacker model.

| Threat | Mitigation | Status |
|---|---|---|
| Fake requests pretending to be Twilio | Check `X-Twilio-Signature` on the webhook and the WebSocket handshake | Built |
| A stranger calls the number | Caller-ID allowlist; unknown numbers get `<Reject/>` before the call is answered, which also costs nothing | Built |
| Caller-ID spoofing | A PIN on top of the allowlist, compared in constant time, with the call ended after 3 wrong tries | Built |
| Letting other people try it | Demo mode: unknown callers get a restricted session that can only run harmless, prewritten demo tasks | Built (task tools turned off for demo callers) |
| **Prompt injection** from web pages or files | Page and file text is marked untrusted. The worker refuses to fill password or card fields. Every tool has a risk level, and changes and anything that sends data out need the owner's approval (section 7). Once a task has read private data, every outbound action needs approval. | Built for the browser (approvals); files and terminal follow |
| API key leaks | Keys live in `.env` with permissions `600`, are never committed, and are never placed in a prompt | Built (`.env` is gitignored) |
| Agent damages the host or steals keys | The agent's tools run in a separate hands process as `deskline-agent`: no sudo, no secrets, only shared folders, its own virtual screen, a firewall rule against localhost and the home network, systemd sandboxing. The keys stay with the brain (`deskline`) (section 8) | Planned (milestone 4b); today everything runs as the owner during development |
| Runaway costs | A step and time limit per task (built), a daily task cap and Twilio usage triggers (planned) | Partly built |
| Malicious dependencies | Few dependencies, a locked `uv.lock` with hashes, `pip-audit` in CI | Partly built (minimal dependency list) |
| Losing track of what happened | An append-only action log per task, shown live on the dashboard | Built |
| Someone else opens the dashboard | Not on the internet at all: the public tunnel only forwards `/twiml` and `/relay`, and the dashboard is served on the owner's tailnet (Tailscale Serve, no Funnel). Off unless a 12+ character password is set. Signed, expiring HttpOnly SameSite=Strict cookies; a global lockout after 10 failures in 15 minutes; requests from other origins refused | Built |
| A web page attacks the dashboard (stored XSS through task results or step notes) | All server text is inserted as plain text, never HTML. A strict Content-Security-Policy allows only the dashboard's own scripts (the Twilio SDK is served locally) and connections to Twilio's voice hosts; framing is denied | Built |
| Leaking shared files | Only folders the owner lists are visible to the sandbox user; the rest of the home folder is unreadable by OS permissions. Reading is free, moving and renaming need approval, deleting goes to a trash folder. After reading private data, outbound actions need approval | Built |
| Abuse of the terminal | Runs as the sandbox user (no sudo, shared folders only, other users' processes hidden). Read-only commands on an allowlist run freely, directly and without a shell, so nothing set up in the shell (aliases, functions, PATH) changes them; every other command is shown word for word for approval, whatever the approval settings say. Command output taints the task. git isn't on the allowlist, because a repository's config can make it run programs | Built |
| Someone takes over the agent's apps | Take-over is only in the tailnet-only dashboard and asks for the dashboard password again; only one controller at a time; taking over and handing back go in the step log (what the owner types doesn't, as it may be a password); control returns to the agent after 10 idle minutes | Built |
| Someone else calls in as the dashboard | Voice access tokens are signed with the API key secret, issued only to a signed-in dashboard, last an hour and can only call out through the TwiML App. The webhook still checks Twilio's signature, and the `client:` identity is honoured only while browser calling is configured | Built |

## 5. Model strategy

- Every provider sits behind one OpenAI-compatible client, set by `LLM_BASE_URL`, `LLM_API_KEY` and `LLM_MODEL`.
- **Default model: `deepseek-flash`** (DeepSeek V4.1 Flash). It is cheap, supports tool calls and can read images, so one model covers both roles. `deepseek-v4-pro` is stronger but can't read images.
- **Front desk:** thinking mode **off** (`LLM_EXTRA_BODY={"thinking": {"type": "disabled"}}`, the default). DeepSeek turns thinking on by default, and the silent reasoning before each reply would sound like dead air on a call. Measure the time to the first word on real calls.
- **Worker:** thinking can be on here, because nobody is waiting on the line. It reads the page as text first (the page's structure and clickable elements, through Playwright), which is cheaper and more reliable. It sends a screenshot to the same Flash model only when a screen has no readable structure. Screenshots cost at most about 1,024 tokens each.
- **DeepSeek requirement:** when thinking is on and a request includes tools, every earlier turn's `reasoning_content` must be sent back, or the API returns a 400 error. The front desk already keeps it in the history.
- **Cost (Flash, per million tokens):** $0.30 input / $1.20 output at peak, half that off-peak. Repeated prompt prefixes cost $0.006. Peak is 01:00–04:00 and 06:00–10:00 UTC on weekdays (08:00–11:00 and 13:00–17:00 WIB). A ten-turn call is roughly 20k input tokens, under one US cent.

## 6. Providers and how to swap them

Deskline starts on Twilio because Conversation Relay hands it text rather than raw audio, so a natural, interruptible call works from day one. Twilio is still only one choice at the edge. The core (front desk, task store, worker, live feed, dashboard login) has no Twilio code; the front desk takes text in and streams text out.

| Seam | Today | Interface in the code | Alternatives |
|---|---|---|---|
| Language model | Any OpenAI-compatible API | `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL`, `LLM_EXTRA_BODY` | DeepSeek, OpenRouter, OpenAI, Ollama, any compatible server |
| Notifier | Twilio SMS | `Notifier` protocol (`notify.py`) | Other SMS providers, Telegram, email |
| Worker | Playwright + Chromium | `Executor` protocol (`worker.py`) | Other browsers; a desktop-control worker |
| HTTPS tunnel | Cloudflare Tunnel (named) | None needed: `PUBLIC_BASE_URL` | ngrok, Tailscale Funnel, a reverse proxy on a server |
| Voice channel | Twilio Conversation Relay | **Not yet an interface**: `CallSession` reads and writes Conversation Relay messages directly | Another provider's call audio stream, a browser microphone, the pendant |
| Call webhook and request signing | Twilio `/twiml` and `X-Twilio-Signature` | `app.py`, `security.py` | Each provider brings its own |
| Calling from the dashboard | Twilio Voice JS SDK and access tokens | `dashboard.py`, `static/vendor/` | A WebRTC or WebSocket audio connection straight to the gateway |

### The voice transport, when a second voice channel arrives
`CallSession` already holds the logic that doesn't depend on Twilio: the PIN gate, interruptions, streaming replies and hanging up. Only its message parsing and formatting do. The planned change is a small voice transport interface between them:

- **In:** call started (with caller identity), heard text, keypad digit, interrupted after the words actually heard, call ended.
- **Out:** say text (streamed, with an end-of-turn marker), hang up with a reason.

Conversation Relay becomes the first adapter. This is added when a second voice channel is built, not before, so there is never an interface with only one user.

### Running voice ourselves
Most providers, and every channel we would build ourselves, deliver raw audio rather than text. A self-hosted voice adapter then has to do what Conversation Relay does today: speech-to-text (for example Whisper), detecting when the speaker has finished, noticing interruptions, and text-to-speech (for example Piper or Kokoro), all fast enough that a reply starts in about a second. Open-source voice pipeline frameworks such as Pipecat and LiveKit Agents handle this part. The phone network itself still needs a carrier for the number (a SIP trunk, or a voice-capable LTE modem with a local SIM), but a pendant or a browser microphone needs no carrier at all.

## 7. Apps, permissions and take-over

### Registered apps
The owner registers the apps Deskline may use; nothing else is available to it. An app is a named set of tools, and every tool declares a risk level:

| Risk | Meaning | Default |
|---|---|---|
| **read** | Looks at something: read a page, list a folder, run `git status` | Runs on its own |
| **change** | Changes something that can be undone: move or rename a file, fill a form field | Needs approval |
| **send** | Sends data out or can't be undone: submit a form, pay, send a message, run an arbitrary command | Needs approval |

| App | Read tools | Change and send tools |
|---|---|---|
| Browser | open a page, click links, scroll, screenshot | type, choose, submit; login, payment and sending pages stop for the owner |
| Files (shared folders) | list, read, search | move, rename, create folders; delete moves to a trash folder |
| Terminal | allowlisted read-only commands in shared folders | any other command, shown word for word |

A task names the apps it may use: picked on the dashboard or by phone ("Terminal: why did the backup fail?"), or agreed by the front desk. The worker only receives those apps' tools. Least privilege is the default, so a terminal task can't browse the web.

**Taint rule.** Private data, untrusted content and a way to send data out are the combination that makes prompt injection dangerous. Once a task has read from shared files or the terminal, every *send* action needs approval for the rest of the task, even in apps where it would otherwise be allowed.

### Approvals
1. The worker asks for a tool that needs approval. The policy layer records a pending approval: the task, the tool, its exact arguments (the command, the URL, the file paths) and the risk.
2. The task moves to **waiting for you**. The notifier sends a short message, and the dashboard shows Approve and Deny with the arguments as plain text.
3. The worker waits on the task store, the same way it waits for new tasks. Approve runs the tool. Deny, or no answer within 10 minutes, returns "the owner declined" to the model, so it can try another way or give up.
4. Every decision goes in the step log. On a call, the front desk can read out pending approvals and take the answer: a decline by voice, an approval only with the keypad (press 1), so words on a web page can never talk the model into approving. With `CALL_FOR_APPROVALS`, Deskline calls the owner when an approval is waiting (PIN first, at most every 10 minutes).

### Take-over
The owner can take control of the app a task is using, and give it back.
- **Take over** asks for the dashboard password again and moves control from the agent to the owner. The worker pauses. Only one controller at a time, and the owner's actions are logged too.
- **Hand back** resumes the worker, which looks at the screen again before acting.
- **Terminal:** the agent and the owner share one tmux session. The agent sends keys and reads the screen as text. The owner gets a terminal in the dashboard attached to the same session.
- **Browser:** the live screen in the dashboard becomes clickable, with a typing box, keys a phone keyboard lacks, scrolling, an address bar and Back, all forwarded to the agent's browser through the hands. Other desktop apps aren't part of Deskline: the agent only has the browser, files and terminal.
- **Login handoff:** the worker never types passwords. At a login page it calls `ask_owner_to_log_in`, which always asks the owner (whatever the approval settings say). The owner takes over, logs in, hands back and presses **I've logged in**; the task carries on and the site is kept as a login. The credentials never reach the model: the agent's page view leaves out the values of password, card and one-time-code fields.

All of this lives only in the tailnet-only dashboard, never on the public address.

## 8. Brain and hands: how Deskline is isolated

### Two processes, two users
| | Brain | Hands |
|---|---|---|
| Linux user | `deskline` | `deskline-agent` |
| Runs | Gateway, front desk, worker loop, approval policy, notifier, all model calls | Chromium on the virtual screen (Xvfb `:99`), the tmux terminal, file tools |
| Holds | `.env` (keys, PIN, dashboard password), the task database, the session-signing key | Its browser profile, a trash folder, access to shared folders |
| Can't touch | Shared folders | Any secret, the database, localhost or the home network (firewall rule by user) |

The brain decides, the hands act. The brain sends one action at a time (`observe`, `click`, `list_folder`, `run_command`, …) over a Unix socket (`/run/deskline/hands.sock`, owned by `deskline-agent`, group `deskline`, mode 660) and gets back a text observation, a screenshot or an error. Everything the hands return is treated as untrusted, like page text today.

Why: the agent's tools run where prompt injection lands. With this split, a terminal command, a malicious page or a compromised browser runs as a user that has no keys and can't read `.env`, the brain's memory or the database. A single `deskline` user, as first planned, would let `cat .env` reveal every key.

For development and tests, the hands run inside the brain's process behind the same interface (`HANDS_SOCKET` empty).

In code (built): `hands.py` holds the `Hands` interface and `BrowserHands`, the only code that touches Playwright, where the private-address guard and the refusal to fill password and card fields live. `hands_rpc.py` is the socket: one JSON object per line with request ids, so a dashboard frame never waits behind a page load. The `deskline-hands` server reads its settings from environment variables only, never `.env`, creates the socket mode 660, and also checks the caller's user id (`SO_PEERCRED`). The brain parses every answer strictly, with size limits, as untrusted data. If the hands are down, the task fails with "the agent's hands aren't running".

### Shared folders
- The owner lists folders in `SHARES` in `.env`, each with a name and `ro` or `rw`: `SHARES=Work=/home/me/Work:rw;Photos=/home/me/Pictures:ro`.
- The installer bind-mounts each one to `/srv/deskline/shared/<name>`, only inside the hands service (a systemd drop-in with `ProtectHome=tmpfs` and `BindPaths`). The hands never get access to the owner's home folder, which stays `700`.
- Access is granted with ACLs: `rwX` (or `rX` for read-only) for `deskline-agent`, plus default ACLs so files the agent creates stay fully usable by the owner.
- Delete, and overwriting a file, move the old copy to the hands' trash folder (`/var/lib/deskline-agent/trash/`), so nothing the agent does on a share is lost.
- The first shared folder is `SandboxTest` (read-write, every change with approval). It's in `.gitignore`.

### File transfer between the computer and the phone
Two built-in shared folders carry files between the owner's phone and the computer: `To phone` and `From phone`, under `/srv/deskline/transfer/`.
- **By hand:** the dashboard's Files tab lists `To phone` with a download button for each file, and has an upload button that puts files into `From phone`. Both work only on the tailnet, behind the dashboard session; there are no public links.
- **By the agent:** "send me last month's invoices" makes the agent copy the files into `To phone` (a *change*, so it asks first unless change approvals are off), then a notice says how many files are ready, never their names. "File the photos I uploaded into Receipts" reads from `From phone`.
- **Automatic, optional:** to have a folder on the phone fill itself, the owner runs Syncthing (open source, device to device over the tailnet, relays and global discovery off) on the two transfer folders. Deskline only reads and writes the folders, so the manual and automatic modes work the same for it.
- Copying into `To phone` isn't *outbound*, because it only reaches the owner on the private network, so it doesn't trip the taint rule.
- Files from the phone are untrusted input, like web pages: never executed, names cleaned, uploads limited in size (`UPLOAD_MAX_MB`, default 100).
- Not used: Taildrop, because sending needs Tailscale operator rights that would let the brain change network settings (Funnel included); push-service attachments, because files would pass through someone else's server.

### Notifications
Notifiers are a list, each optional:
- **ntfy** (push to the phone through ntfy.sh, on a long random topic): short notices only, such as "Task 4 needs your OK" or "Task 4 is done", with a link to the tailnet dashboard. No task text, results or file contents, because they pass through a public server.
- **Twilio SMS**: results, once the account is live.
- **Log**: always.

### Queue and approvals
One task runs at a time, because tasks share one browser and one screen. A task waiting for approval holds the queue for at most 10 minutes (`APPROVAL_TIMEOUT_SECONDS`, default 600); the dashboard shows queued tasks as waiting behind it.

### Browser logins
The agent never types passwords: the owner logs in through take-over. Sites the owner has logged in to (the page's host when the agent asked and when the owner pressed I've logged in) are kept in the hands' data folder and listed on the dashboard with a **Forget** button that clears their cookies. Cookies of any other site are cleared after each task. Approvals still guard every send, logged in or not.

### Model
One OpenAI-compatible client. During development: OpenRouter's free Muse Ember 1.1, which can read screenshots (tested) but needs about 1,000 output tokens per step because it reasons first, and allows 50 requests a day. Before testing milestones 6–7 and recording the demo, a one-time $10 OpenRouter credit raises that to 1,000 a day. DeepSeek V4.1 Flash stays the paid fallback.

### History and privacy
Task descriptions, step logs, results and approvals are kept for `KEEP_HISTORY_DAYS` days (default 30; `0` keeps them forever), then deleted by the brain at startup and once a day. Any task can also be deleted from the dashboard. Screenshots are never written to disk: the live view keeps only the latest frame in memory, and screenshots sent to the model exist only for that request.

### Take-over tools
- **Terminal:** the hands run the agent's terminal in tmux. The dashboard shows its screen as text, with a line to type into and buttons for the keys a phone keyboard lacks (Ctrl-C, Tab, arrows, Esc). Typing goes dashboard → brain → hands socket → `tmux` on the agent's session, so the owner and the agent see the same terminal. (The first plan was xterm.js; a text screen works better with phone keyboards and needs no inline styles under the dashboard's CSP.)
- **Screen:** the brain forwards the owner's clicks (as fractions of the picture), typing and keys to the hands, which play them in the agent's browser with Playwright, and the dashboard shows a fresh screenshot about every 0.7 seconds. (The first plan was x11vnc and noVNC; forwarding through Playwright needs no extra server, no extra socket and no extra licence, and works the same on a phone.) The owner's address bar goes through the same host guard as the agent.
- Neither is ever reachable from the network: both are relayed by the brain to the tailnet-only dashboard, behind the session and a fresh password check.

### Choosing apps for a task
- The built-in apps are Browser, Files and Terminal. `DESKLINE_APPS` in `.env` lists the ones that are enabled, and shared folders come from `SHARES`.
- The dashboard's new-task box has an app picker with Browser preselected.
- The front desk's `start_task` takes an `apps` list. Browser is the default; it adds Files or Terminal only when the owner names them ("in SandboxTest", "in the terminal"), and says which apps it chose when it confirms the task.
- The worker gives the model only the tools of the chosen apps.

### MCP tools
- Only MCP servers listed in `mcp.json` are loaded (next to `.env`; the installer copies it to `/etc/deskline-agent/mcp.json`, readable only by root and `deskline-agent`, because it may hold the servers' own tokens). They run inside the hands as `deskline-agent`, never in the brain, over stdio. Each server becomes an app called `mcp-<name>` in the picker. See `mcp.example.json`.
- Risk levels come from MCP's tool annotations: `readOnlyHint` → read; not read-only and `destructiveHint: false` → change; destructive, or no annotations at all → send. Following MCP's own defaults, missing hints count as destructive and open-world.
- `openWorldHint` marks a tool as outbound, so the taint rule applies to it.
- Annotations come from the server, so they're hints, not guarantees. The owner can override any tool's risk in `mcp.json`, and mark tools that read private data, which taints the task.
- Tool results are untrusted, like page text.

## 9. Build order

| # | Milestone | Proves |
|---|---|---|
| 1 | **Call works**: TwiML, WebSocket, PIN gate, streamed LLM replies, interruptions, task tools, SMS when a task finishes (the worker is a stand-in) | The voice experience and the security gate |
| 2 | **Real worker** (built): sandbox user, Xvfb, Playwright browser tasks, action log | It actually does computer work |
| 3 | **Dashboard** (built; calling awaits a real-account test): live screenshots, task log, stop button and new tasks behind a login; a Call button using the Voice JS SDK | Anyone can try it without a phone; the "watch it work" moment |
| 4 | **Permissions and approvals** (built: risk levels, the taint rule, approvals on the dashboard and in `deskline-task`, a text notice; choosing apps per task arrives with the second app in milestone 5) | Nothing risky happens without the owner |
| 4b | **Isolation and notifications** (built and installed on the laptop): the brain/hands split (section 8), two users, the reviewed install script, systemd services for Deskline, Xvfb and the tunnel, ntfy push notices, the history setting (`KEEP_HISTORY_DAYS`) and task deletion | The agent's tools can't reach any secret; approvals reach the phone; it survives reboots |
| 5 | **Shared folders and file transfer** (built: the Files app with list, read including PDFs, search, make folder, move, copy, write and delete to the trash; the app picker on the dashboard and in `start_task`; `To phone` / `From phone` with the dashboard's Files card and `send_to_phone`; bind mounts and ACLs in the installer): file tools limited to folders the owner lists; trash instead of delete; choosing apps per task; `To phone` / `From phone` with the dashboard's Files tab (download and upload) and a "send to phone" action; a Syncthing setup note | Useful work on real files, safely, and files to and from the phone |
| 6 | **Terminal** (built: `run_command`, `read_terminal` and `press_key` on a shared tmux session; read-only commands from an allowlist run directly; take-over from the dashboard with a password check): the agent works through a tmux session; the owner can take over in a dashboard terminal | The agent can run commands, and the owner can always step in |
| 7 | **Take-over for the browser** (built: a clickable live screen, typing and keys, the login handoff, kept logins with Forget, cookies of other sites cleared after each task): a clickable live screen; the login handoff | Logins without the model ever seeing a password |
| 8 | **Phone and hardening** (built: pending approvals on calls, declined by voice and approved only with the keypad; optional callbacks; MCP servers as apps; daily limits on tasks and model requests. The demo video is the owner's):  approvals and progress on calls and callbacks, MCP tools under the same permissions, usage limits, the demo video | Complete for the hackathon (Jan 25) |
| 9 | *Later:* lessons memory, persona polish, the voice transport interface (section 6), then the pendant as a second voice channel | Learning from mistakes; no lock-in to one voice provider; custom hardware |
