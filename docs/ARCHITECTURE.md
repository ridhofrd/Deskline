# Deskline: architecture

Deskline is a computer-use agent that lives on a spare Linux laptop. You give it work with your voice over a phone call. It does the work on its own sandboxed desktop. Then it calls or texts you back with the result, or with a question when it needs your decision.

## 1. Goals and non-goals

**Goals**
- Start a task with a normal phone call, from any phone, without an app.
- Keep the call natural: replies start in under a second, and you can interrupt the agent.
- Long tasks run in the background, and the agent reports back by callback or SMS.
- A web page on the phone shows the agent's live screen, the task log and a stop button.
- Any model provider: DeepSeek, OpenAI, Anthropic, OpenRouter or a local Ollama. The provider is set in config, not in code.
- A persona, and lessons the agent learns from its own mistakes.
- Safe enough to leave running at home for months.

**Non-goals for the hackathon**
- Controlling the owner's real desktop session. The agent only gets its own sandbox.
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
| **Gateway** | The only thing exposed to the internet. Checks Twilio signatures, authenticates callers and serves the TwiML, the WebSocket and the dashboard. | FastAPI, uvicorn |
| **Front desk** | Talks with the caller. Keeps replies short and quick. Can start, check and cancel tasks, but never touches the computer. | OpenAI-compatible streaming client (DeepSeek by default) |
| **Task store** | Durable queue and history of tasks, so a restart doesn't lose work. | SQLite |
| **Worker** | Runs one task at a time in the sandbox: look, decide, act, repeat. Asks for approval before risky actions. | Playwright (page text) first, screenshots plus a vision model as fallback |
| **Sandbox** | A separate Linux user with its own virtual X display. It holds none of your files, logins or keys. | Xvfb, a light window manager, Chromium |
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
| Judges need access | Demo mode: unknown callers get a restricted session that can only run harmless, prewritten demo tasks | Built (task tools turned off for demo callers) |
| **Prompt injection** from web pages | Page text is marked untrusted. The worker is told never to pay, send, delete or log in, and it refuses to fill password or card fields. Approval by phone comes in milestone 4. The sandbox holds nothing worth stealing. | Partly built |
| API key leaks | Keys live in `.env` with permissions `600`, are never committed, and are never placed in a prompt | Built (`.env` is gitignored) |
| Agent damages the host | It runs as a separate user with no sudo, its own home and its own virtual screen, under systemd sandboxing. It can't open local files or reach localhost or the home network. | Built (`deploy/`, not yet run on CachyOS) |
| Runaway costs | A step and time limit per task (built), a daily task cap and Twilio usage triggers (planned) | Partly built |
| Malicious dependencies | Few dependencies, a locked `uv.lock` with hashes, `pip-audit` in CI | Partly built (minimal dependency list) |
| Losing track of what happened | An append-only action log per task, shown live on the dashboard | Built |
| Someone else opens the dashboard | Off unless a 12+ character password is set. Signed, expiring HttpOnly SameSite=Strict cookies; a global lockout after 10 failures in 15 minutes; requests from other origins refused | Built |
| A web page attacks the dashboard (stored XSS through task results or step notes) | All server text is inserted as plain text, never HTML. A strict Content-Security-Policy allows only the dashboard's own scripts (the Twilio SDK is served locally) and connections to Twilio's voice hosts; framing is denied | Built |
| Someone else calls in as the dashboard | Voice access tokens are signed with the API key secret, issued only to a signed-in dashboard, last an hour and can only call out through the TwiML App. The webhook still checks Twilio's signature, and the `client:` identity is honoured only while browser calling is configured | Built |

## 5. Model strategy

- Every provider sits behind one OpenAI-compatible client, set by `LLM_BASE_URL`, `LLM_API_KEY` and `LLM_MODEL`.
- **Default model: `deepseek-flash`** (DeepSeek V4.1 Flash). It is cheap, supports tool calls and can read images, so one model covers both roles. `deepseek-v4-pro` is stronger but can't read images.
- **Front desk:** thinking mode **off** (`LLM_EXTRA_BODY={"thinking": {"type": "disabled"}}`, the default). DeepSeek turns thinking on by default, and the silent reasoning before each reply would sound like dead air on a call. Measure the time to the first word on real calls.
- **Worker:** thinking can be on here, because nobody is waiting on the line. It reads the page as text first (the page's structure and clickable elements, through Playwright), which is cheaper and more reliable. It sends a screenshot to the same Flash model only when a screen has no readable structure. Screenshots cost at most about 1,024 tokens each.
- **DeepSeek requirement:** when thinking is on and a request includes tools, every earlier turn's `reasoning_content` must be sent back, or the API returns a 400 error. The front desk already keeps it in the history.
- **Cost (Flash, per million tokens):** $0.30 input / $1.20 output at peak, half that off-peak. Repeated prompt prefixes cost $0.006. Peak is 01:00–04:00 and 06:00–10:00 UTC on weekdays (08:00–11:00 and 13:00–17:00 WIB). A ten-turn call is roughly 20k input tokens, under one US cent.

## 6. Build order

| # | Milestone | Proves |
|---|---|---|
| 1 | **Call works**: TwiML, WebSocket, PIN gate, streamed LLM replies, interruptions, task tools, SMS when a task finishes (the worker is a stand-in) | The voice experience and the security gate |
| 2 | **Real worker** (built): sandbox user, Xvfb, Playwright browser tasks, action log | It actually does computer work |
| 3 | **Dashboard** (built; calling awaits a real-account test): live screenshots, task log, stop button and new tasks behind a login; a Call button using the Voice JS SDK | Judges can test without a phone; the "watch it work" moment |
| 4 | **Approvals and callbacks**: the worker pauses and Twilio calls you to approve; lessons memory; persona polish | Spoken progress updates; learning from mistakes |
| 5 | **Hardening and submission**: systemd service, usage limits, demo mode tasks, video, write-up | Stays up through judging (Feb 4–17) |
| 6 | *Stretch:* pendant client through the phone app and the Twilio Voice SDK | Custom hardware |

Hackathon deadline: **Jan 25, 2027, 5:00 PM PT**.
