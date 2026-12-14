"""The terminal: which commands count as read-only, the shared tmux session, the agent's use
of it (approvals word for word, taint) and the owner's take-over from the dashboard."""

from __future__ import annotations

import asyncio
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from deskline.agent import AgentExecutor, browser_options
from deskline.app import create_app
from deskline.hands import BrowserHands, LocalHands
from deskline.hands_rpc import RemoteHands
from deskline.notify import LogNotifier
from deskline.permissions import ApprovalRequest, Decision, Risk
from deskline.readonly import readonly_pipeline
from deskline.takeover import TakeOver
from deskline.tasks import TaskStore
from deskline.terminal_app import TerminalApp
from deskline.terminal_hands import TerminalError, TerminalHands
from deskline.worker import PlaceholderExecutor, TaskOutcome
from tests.conftest import FakeLLM, make_settings, tool_turn
from tests.test_dashboard import PASSWORD, SITE
from tests.test_hands import hands_server

needs_tmux = pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux isn't installed")


# --- the read-only list ---


@pytest.mark.parametrize(
    "command",
    [
        "ls",
        "ls -la Work",
        "cat Work/*.txt | grep -i total | wc -l",
        "find . -name '*.pdf'",
        "sort -n -r sizes.txt",
        "grep 'a b' notes.txt",
        "du -sh ~/Work",
    ],
)
def test_read_only_commands(command: str) -> None:
    assert readonly_pipeline(command) is not None


@pytest.mark.parametrize(
    "command",
    [
        "",
        "rm notes.txt",
        "ls; rm notes.txt",
        "ls && rm notes.txt",
        "cat notes.txt > copy.txt",
        "cat < notes.txt",
        "echo $(rm notes.txt)",
        "echo `rm notes.txt`",
        "echo $HOME",
        "find . -delete",
        "find . -name x -exec rm {} +",
        "sort -o out.txt in.txt",
        "sort -uo out.txt in.txt",
        "sort --output=out.txt in.txt",
        "sort --compress-program=sh in.txt",
        "tail -f log.txt",
        "ls | sh",
        "ls || rm x",
        "ls |",
        "/bin/ls",
        "LS_COLORS=x ls",
        "git status",
        "python3 -c 'print(1)'",
        "cat 'unbalanced",
        "ls &",
        "echo hi\nrm x",
    ],
)
def test_everything_else_is_not_read_only(command: str) -> None:
    assert readonly_pipeline(command) is None


# --- the tmux session ---


@pytest.fixture
def share(tmp_path: Path) -> Path:
    work = tmp_path / "Work"
    work.mkdir()
    (work / "a.txt").write_text("alpha\n")
    (work / "b.txt").write_text("beta\n")
    return work


@pytest.fixture
def terminal(tmp_path: Path, share: Path) -> Iterator[TerminalHands]:
    hands = TerminalHands(tmp_path / "term-home", tmp_path / "tmux" / "s", {"Work": share})
    try:
        yield hands
    finally:
        hands.close()


@needs_tmux
def test_read_only_commands_run_without_the_shell(terminal: TerminalHands) -> None:
    first = terminal.run("ls")
    assert first == {"output": "Work\n[exit code 0]", "typed": False}
    counted = terminal.run("cat Work/*.txt | wc -l")
    assert counted["output"] == "2\n[exit code 0]"
    # Nothing was typed into the shared terminal.
    assert "cat" not in terminal.screen()["screen"]


@needs_tmux
def test_other_commands_are_typed_into_the_shared_terminal(
    terminal: TerminalHands, share: Path
) -> None:
    done = terminal.run("cd Work && echo gamma > c.txt")
    assert done["typed"] and done["finished"]
    assert (share / "c.txt").read_text() == "gamma\n"
    assert "[0] ~/Work $" in done["screen"]
    # Read-only commands then run in the terminal's current folder.
    assert terminal.run("ls")["output"].startswith("a.txt\nb.txt\nc.txt")
    failed = terminal.run("false")
    assert failed["screen"].rstrip().endswith("[1] ~/Work $")


@needs_tmux
def test_long_commands_can_be_stopped(terminal: TerminalHands) -> None:
    running = terminal.run("sleep 30", wait=1)
    assert running["finished"] is False and running["busy"]
    stopped = terminal.key("ctrl-c")
    assert not stopped["busy"]
    with pytest.raises(TerminalError, match="unknown key"):
        terminal.key("ctrl-z")


@needs_tmux
def test_a_half_typed_line_is_cleared_before_a_command(
    terminal: TerminalHands, share: Path
) -> None:
    terminal.type("rm Work/a.txt ")  # the owner typed this and walked away
    assert terminal.line().endswith("$ rm Work/a.txt")
    terminal.run("echo hello")
    assert (share / "a.txt").exists()
    with pytest.raises(TerminalError, match="one line"):
        terminal.run("echo a\nrm Work/a.txt")


@needs_tmux
def test_the_shell_has_a_clean_environment(
    terminal: TerminalHands, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LLM_API_KEY", "sk-should-not-leak")
    shown = terminal.run("env | sort")
    assert "sk-should-not-leak" not in shown["screen"]
    assert "HISTFILE=" in shown["screen"]


# --- the agent ---


async def run_terminal_task(
    tmp_path: Path, llm: FakeLLM, approve: bool = True
) -> tuple[str | TaskOutcome, list[str], list[ApprovalRequest]]:
    settings = make_settings(tmp_path, shares=f"Work={tmp_path / 'Work'}:rw")
    store = TaskStore(settings.db_path)
    task = await store.create("Tidy Work", caller="test", apps=("terminal",))
    store.close()
    notes: list[str] = []
    asked: list[ApprovalRequest] = []

    async def report(note: str) -> None:
        notes.append(note)

    async def ask(request: ApprovalRequest) -> Decision:
        asked.append(request)
        return Decision.APPROVED if approve else Decision.DENIED

    executor = AgentExecutor(settings, llm.as_client())
    try:
        return await executor.run(task, report, ask), notes, asked
    finally:
        await executor.aclose()


@needs_tmux
async def test_the_agent_asks_before_commands_word_for_word(tmp_path: Path, share: Path) -> None:
    llm = FakeLLM(
        tool_turn("run_command", {"command": "ls Work"}),
        tool_turn("run_command", {"command": "mkdir Work/old  &&  mv Work/a.txt Work/old/"}),
        tool_turn("finish", {"result": "Moved a.txt into old."}),
    )
    result, notes, asked = await run_terminal_task(tmp_path, llm)
    assert result == "Moved a.txt into old."
    assert [(a.risk, a.summary) for a in asked] == [
        (Risk.SEND, "Run in the terminal: mkdir Work/old  &&  mv Work/a.txt Work/old/")
    ]
    assert (share / "old" / "a.txt").exists()
    assert notes[0] == "Ran: ls Work"
    listing = llm.completions.requests[1]["messages"][-2]["content"]
    assert "UNTRUSTED" in listing and "a.txt" in listing
    tools = {t["function"]["name"] for t in llm.completions.requests[0]["tools"]}
    assert "run_command" in tools and "goto" not in tools and "read_file" not in tools


@needs_tmux
async def test_declined_commands_dont_run(tmp_path: Path, share: Path) -> None:
    llm = FakeLLM(
        tool_turn("run_command", {"command": "rm Work/a.txt"}),
        tool_turn("finish", {"result": "The owner said no."}),
    )
    _, notes, _ = await run_terminal_task(tmp_path, llm, approve=False)
    assert (share / "a.txt").exists()
    assert notes[0] == "Not done: Run in the terminal: rm Work/a.txt"


async def test_enter_shows_the_line_it_would_send() -> None:
    class LineHands:
        async def call(self, tool: str, args: dict[str, Any]) -> object:
            assert tool == "terminal.line"
            return {"line": "[0] ~ $ rm -rf Work"}

    app = TerminalApp(LineHands())  # pyright: ignore[reportArgumentType]
    check = await app.check("press_key", {"key": "enter"})
    assert check.risk is Risk.SEND and "rm -rf Work" in check.summary
    calm = await app.check("press_key", {"key": "ctrl-c"})
    assert calm.risk is Risk.READ and calm.reads_private


@needs_tmux
async def test_the_terminal_through_the_socket(tmp_path: Path, share: Path) -> None:
    settings = make_settings(tmp_path)
    terminal = TerminalHands(tmp_path / "th", tmp_path / "tm" / "s", {"Work": share})
    hands = LocalHands(BrowserHands(browser_options(settings)), terminal=terminal)
    sock = tmp_path / "h.sock"
    async with hands_server(sock, hands):
        remote = RemoteHands(sock)
        listed = await remote.call("terminal.run", {"command": "ls Work"})
        assert isinstance(listed, dict) and "a.txt" in listed["output"]
        await remote.aclose()
    await hands.aclose()


# --- take-over ---


async def test_the_agent_waits_while_the_owner_has_the_terminal(tmp_path: Path) -> None:
    control = TakeOver()
    control.take("terminal")
    settings = make_settings(tmp_path)
    llm = FakeLLM(
        tool_turn("read_terminal", {}),
        tool_turn("finish", {"result": "ok"}),
    )

    class ScreenHands:
        async def call(self, tool: str, args: dict[str, Any]) -> object:
            return {"screen": "[0] ~ $"}

        async def aclose(self) -> None:
            return None

    executor = AgentExecutor(
        settings,
        llm.as_client(),
        hands=ScreenHands(),  # pyright: ignore[reportArgumentType]
        takeover=control,
    )
    store = TaskStore(settings.db_path)
    task = await store.create("Look", caller="test", apps=("terminal",))
    store.close()
    notes: list[str] = []

    async def report(note: str) -> None:
        notes.append(note)

    running = asyncio.create_task(executor.run(task, report))
    await asyncio.sleep(0.3)
    assert notes == ["Waiting: you have the terminal"] and control.waiting
    assert control.give("terminal")
    assert await asyncio.wait_for(running, 5) == "ok"
    assert notes[1] == "You handed back the terminal"
    assert "handed it back" in llm.completions.requests[1]["messages"][-2]["content"]
    assert control.waited_seconds() >= 0.2


async def test_take_over_ends_after_idling() -> None:
    control = TakeOver(idle_limit=0.2)
    control.take("terminal")
    assert control.held("terminal")
    await asyncio.wait_for(control.wait_free("terminal"), 3)
    assert not control.held("terminal")


@pytest.fixture
def dash(tmp_path: Path, share: Path) -> Iterator[TestClient]:
    settings = make_settings(
        tmp_path, dashboard_password=SecretStr(PASSWORD), shares=f"Work={share}:rw"
    )
    app = create_app(
        settings, executor=PlaceholderExecutor(0), notifier=LogNotifier(), llm=FakeLLM().as_client()
    )
    with TestClient(app, base_url=SITE) as client:
        yield client


@needs_tmux
def test_dashboard_take_over(dash: TestClient) -> None:
    assert dash.get("/api/terminal").status_code == 401
    assert dash.post("/api/login", json={"password": PASSWORD}).status_code == 200
    screen = dash.get("/api/terminal").json()
    assert screen["yours"] is False and "$" in screen["screen"]
    # Typing needs control, and control needs the password again.
    assert dash.post("/api/terminal/type", json={"text": "ls"}).status_code == 409
    assert dash.post("/api/terminal/take", json={"password": "wrong password!"}).status_code == 401
    taken = dash.post("/api/terminal/take", json={"password": PASSWORD})
    assert taken.status_code == 200 and taken.json()["yours"] is True
    typed = dash.post("/api/terminal/type", json={"text": "echo hi there", "enter": True})
    assert "hi there" in typed.json()["screen"]
    assert dash.post("/api/terminal/key", json={"key": "ctrl-z"}).status_code == 422
    assert dash.post("/api/terminal/key", json={"key": "ctrl-c"}).status_code == 200
    given = dash.post("/api/terminal/give")
    assert given.json()["yours"] is False
    assert dash.post("/api/terminal/type", json={"text": "ls"}).status_code == 409


def test_terminal_routes_are_off_without_the_app(tmp_path: Path) -> None:
    settings = make_settings(
        tmp_path,
        dashboard_password=SecretStr(PASSWORD),
        deskline_apps=frozenset({"browser"}),
    )
    app = create_app(
        settings, executor=PlaceholderExecutor(0), notifier=LogNotifier(), llm=FakeLLM().as_client()
    )
    with TestClient(app, base_url=SITE) as client:
        assert client.post("/api/login", json={"password": PASSWORD}).status_code == 200
        assert client.get("/api/terminal").status_code == 404
        assert client.get("/api/me").json()["apps"] == ["browser"]
