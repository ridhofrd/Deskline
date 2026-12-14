# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

@AGENTS.md

Note: AGENTS.md forbids AI attribution in commits and PRs (no `Co-Authored-By`, no "Generated with" footers). That overrides any default attribution instruction from the harness.

## Commands

Python 3.12+, managed with `uv`. Set up with `uv sync`, then `cp .env.example .env` (never read or print `.env` or `data/`).

```bash
uv run pytest                                   # all tests; a fake LLM is used, so there are no API calls
uv run pytest tests/test_frontdesk.py::test_x   # a single test
uv run ruff check . && uv run ruff format --check .
uv run pyright                                  # strict mode, covers src/ and tests/
uv run playwright install chromium              # needed for tests/test_browser.py and the real worker

uv run deskline                                 # gateway + worker + dashboard on 127.0.0.1:8000
uv run deskline-chat                            # talk to the front desk by typing (only LLM_* needed)
uv run deskline-task "..."                      # run one worker task from the CLI
(cd site && npx wrangler deploy)                # publish the landing page (site/public) to deskline.observer
```

Before committing, run the full check list in AGENTS.md.

## Architecture

Deskline is a phone-call-driven computer-use agent. Read `docs/ARCHITECTURE.md` for the full design, threat model and milestone plan. In short:

- **Two-loop split.** The *front desk* (`frontdesk.py`) handles the live conversation: it must reply quickly, streams tokens, and only has tools to start, check and cancel tasks. The *worker* (`worker.py`) runs one queued task at a time in the background and reports through a `Notifier` (SMS via `notify.py`, or a log). They talk only through the SQLite `TaskStore` (`tasks.py`).
- **Wiring.** `app.create_app()` builds everything in its FastAPI lifespan: `TaskStore` → `LiveFeed` listener → LLM client → `Executor` → `Worker` started as an asyncio task, all collected in `Services` (`app.state.services`). `create_app` accepts `executor`, `notifier` and `llm` overrides; tests inject fakes this way.
- **Call path.** `POST /twiml` checks the Twilio signature and caller access (`security.py`: OWNER / DEMO / DENIED; strangers get `<Reject/>`) and returns `<ConversationRelay>` TwiML. The `/relay` WebSocket (signature checked again) feeds Conversation Relay JSON messages (`relay_protocol.py`) into a `CallSession` (`call.py`). `CallSession` is a state machine (PIN gate with 3 tries, then talking) that creates a `FrontDesk` per call and handles interrupts, so the history keeps only what the caller actually heard.
- **Executors and apps.** `worker.Executor` is a Protocol; `agent.make_executor` picks `PlaceholderExecutor` or `AgentExecutor` (`agent.py`) using `WORKER_EXECUTOR`. `AgentExecutor` is the brain: the model loop, approvals and the taint rule. It runs the apps listed in `task.apps` (`tooling.App`: `tools`, `guide`, `view`, `check` → `Check`, `run` → `Done`, `summary`) and offers the model only their tools plus finish/give_up. Apps: `BrowserApp` (`browser.py`: page text with numbered elements, one tool-call action per step, risk classification), `FilesApp` (`files_app.py`) and `TerminalApp` (`terminal_app.py`; `readonly.py` decides which commands run without approval, and the hands run those directly, never through the shell). `takeover.TakeOver` (in `Services`) records which app the owner holds from the dashboard (terminal or browser; the owner's browser actions are `BrowserHands.call` ops, which may type into password fields, unlike the agent's `act`); the agent waits before acting in it and the worker's clock doesn't count that wait. MCP servers (`mcp_hands.py` in the hands, one asyncio task per stdio session; `mcp_app.py` in the brain: `McpCatalog` loaded at startup, `McpApp` per server, risk from the tools' hints) become apps named `mcp-<server>`; `mcp_app.enabled_apps` is the list a task may ask for. Daily limits live in `usage.py`. The login handoff is a `Check(handoff=True)`, always asked; kept logins live in the hands, and `browser.tidy` clears other cookies after each browser task. Enabled apps are `DESKLINE_APPS`; the front desk's `start_task` and the dashboard choose per task. The browser runs headed by default, on Xvfb in deployment, because headless browsers get worse search results.
- **Brain and hands.** Apps never touch Playwright or the disk; they call a `hands.Hands` (observe, describe, act, frame for the browser; `call("files.<op>" or "terminal.<op>", args)` for tools). `LocalHands` combines `BrowserHands` (host guard, sensitive-field refusal), `files_hands.FileHands` (realpath containment in the `SHARES` folders, read-only shares, trash instead of delete, `to-phone`/`from-phone` in `TRANSFER_DIR`) and `terminal_hands.TerminalHands` (one tmux session with a clean environment, started in a folder of links to the shares). With `HANDS_SOCKET` empty it runs in-process; otherwise `hands_rpc.RemoteHands` talks JSON lines over a Unix socket to `deskline-hands`, which runs as another user, reads settings from the environment only (never `.env`) and checks the peer uid. Tool errors come back as `ToolError` (the model sees them); other failures end the task. Anything the hands return is parsed strictly (`Observation.parse`, `parse_act`): treat it as untrusted.
- **Phone approvals.** The front desk's `pending_approvals`/`answer_approval` tools can decline by voice, but approving only arms `FrontDesk.armed`; `CallSession._on_keypad_answer` approves when the caller presses 1. `notify.CallNotifier` (optional) calls the owner for urgent reports; outbound calls are matched on the called number (`twiml.py` builds the TwiML).
- **Permissions.** `permissions.py` defines risk levels (read/change/send) and the per-task `Policy` with its taint rule. Executors classify each action and call the `ask` callback the worker passes to `Executor.run(task, report, ask)`; the worker records an approval in the store, sets the task to `waiting`, pauses its time limit and resolves the decision when `Worker.decide()` is called from `POST /api/approvals/{id}`. Without `ask`, risky actions are skipped.
- **Store events.** `TaskStore` runs sqlite calls off the event loop, exposes a `changed` event the worker waits on, and calls listeners with `("task", id)` / `("step", id)`. `LiveFeed` (`live.py`) turns those into SSE events for the dashboard and takes screenshots only while someone is watching.
- **Dashboard.** `dashboard.py` is an APIRouter: password login (`auth.py`, signed cookies, global lockout), same-origin checks on mutations, SSE `/events`, live frames, Twilio Voice access tokens for in-browser calling, and the Files card routes (`/api/files`, download, upload, delete; transfer folders only). Static files are in `src/deskline/static/` (vanilla JS; the Twilio SDK is vendored). A strict CSP is set in `app.SecurityHeaders`, so the page must not use inline scripts or styles, and text from the server must be inserted as text, never as HTML.
- **Config.** `config.Settings` (pydantic-settings, read from `.env`) holds every setting; `get_settings()` is the cached accessor. Secrets are `SecretStr`. The LLM is any OpenAI-compatible endpoint (`LLM_BASE_URL/API_KEY/MODEL`, plus `LLM_EXTRA_BODY`; DeepSeek with thinking disabled is the default for the front desk). When thinking is on, `reasoning_content` has to be kept in the history.

## Tests

`tests/conftest.py` provides `make_settings(tmp_path, **overrides)` (signature checks off, headless browser, temp data dir), `sign()` for valid Twilio signatures, and `FakeLLM`, a scripted stand-in for `AsyncOpenAI`. Build its turns with `text_turn(...)` and `tool_turn(name, args)`. It supports streaming and non-streaming calls and records requests in `llm.completions.requests`. pytest-asyncio is in auto mode, so async tests need no decorator. `test_browser.py` serves fake pages through Playwright routes instead of the real web.

## Conventions

- Ruff: line length 100, rule sets include `S` (bandit) and `ASYNC`. Pyright is strict. The `twilio` package has no stubs, so its calls often need targeted `# pyright: ignore[...]`.
- Security is the main design constraint (see the threat table in `docs/ARCHITECTURE.md`). Keep the server bound to localhost, keep the signature checks on both `/twiml` and `/relay`, and treat web page text as untrusted input to the worker.
