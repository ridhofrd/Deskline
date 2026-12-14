"""Taking over the browser and the login handoff: the owner clicks and types (passwords too)
in the agent's browser, the agent never sees the password, and only the sites the owner
logged in to keep their cookies after a task."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from playwright.async_api import BrowserContext, Route
from pydantic import SecretStr

from deskline.agent import AgentExecutor, browser_options
from deskline.app import create_app
from deskline.hands import BrowserHands, ToolError, _cookie_matches  # pyright: ignore[reportPrivateUsage]
from deskline.notify import LogNotifier
from deskline.permissions import ApprovalRequest, Decision
from deskline.tasks import TaskStore
from deskline.worker import PlaceholderExecutor
from tests.conftest import FakeLLM, make_settings, tool_turn
from tests.test_dashboard import PASSWORD, SITE

LOGIN = """<!doctype html><html><head><title>Sign in</title></head><body>
<form action="/session" method="post">
<label for="user">Email</label><input id="user" name="user">
<label for="pw">Password</label><input id="pw" name="pw" type="password">
<label for="card">Card</label><input id="card" name="cardnumber">
<button type="submit">Sign in</button></form></body></html>"""


async def serve_login(context: BrowserContext) -> None:
    async def handle(route: Route) -> None:
        await route.fulfill(body=LOGIN, content_type="text/html")

    await context.route("https://login.test/**", handle)
    await context.route("https://other.test/**", handle)


@pytest.fixture
async def browser(tmp_path: Path) -> AsyncIterator[BrowserHands]:
    settings = make_settings(tmp_path)
    hands = BrowserHands(browser_options(settings), on_context=serve_login)
    try:
        yield hands
    finally:
        await hands.aclose()


def test_cookie_matching() -> None:
    assert _cookie_matches(".google.com", "accounts.google.com")
    assert _cookie_matches("www.shop.test", "shop.test")
    assert _cookie_matches("shop.test", "www.shop.test")
    assert not _cookie_matches("evilshop.test", "shop.test")
    assert not _cookie_matches("other.test", "shop.test")
    assert not _cookie_matches("", "shop.test")


async def test_the_owner_types_the_password_and_the_agent_never_sees_it(
    browser: BrowserHands,
) -> None:
    await browser.call("goto", {"url": "login.test/"})
    seen = await browser.observe()
    pw = next(e for e in seen["elements"] if e.get("type") == "password")
    card = next(e for e in seen["elements"] if "Card" in e.get("label", ""))
    # The agent may not type into the password field...
    refused = await browser.act("type", {"id": pw["id"], "text": "hunter2"})
    assert "error" in refused["outcome"] or "refuse" in refused["outcome"].lower()
    # ...but the owner can, by clicking it and typing.
    await browser.call("click", {"x": 0.5, "y": 0.5})  # somewhere on the page first
    page = await browser._get_page()  # pyright: ignore[reportPrivateUsage]
    box = await page.locator("#pw").bounding_box()
    assert box is not None
    await browser.call("click", {"x": (box["x"] + 5) / 1280, "y": (box["y"] + 5) / 800})
    await browser.call("type", {"text": "hunter2"})
    card_box = await page.locator("#card").bounding_box()
    assert card_box is not None
    await browser.call("click", {"x": (card_box["x"] + 5) / 1280, "y": (card_box["y"] + 5) / 800})
    await browser.call("type", {"text": "4111111111111111"})
    assert await page.locator("#pw").input_value() == "hunter2"
    after = await browser.observe()
    flat = repr(after)
    assert "hunter2" not in flat and "4111" not in flat
    assert card["id"] > 0
    with pytest.raises(ToolError, match="unknown key"):
        await browser.call("key", {"key": "Meta"})
    with pytest.raises(ToolError, match="blocked"):
        await browser.call("goto", {"url": "http://127.0.0.1:8000/"})


async def test_only_kept_logins_survive_a_task(browser: BrowserHands) -> None:
    await browser.call("goto", {"url": "https://login.test/"})
    context = browser._context  # pyright: ignore[reportPrivateUsage]
    assert context is not None
    await context.add_cookies(
        [
            {"name": "sid", "value": "1", "domain": "login.test", "path": "/"},
            {"name": "track", "value": "2", "domain": "other.test", "path": "/"},
        ]
    )
    kept = await browser.call("keep", {"hosts": ["login.test", "localhost", "not a host"]})
    assert kept == {"hosts": ["login.test"]}
    await browser.call("tidy", {})
    assert [c.get("name") for c in await context.cookies()] == ["sid"]
    assert await browser.call("forget", {"host": "login.test"}) == {"hosts": []}
    assert await context.cookies() == []


# --- the login handoff in a task ---


class HandoffHands:
    """Records what the brain asks of the browser."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def observe(self) -> dict[str, Any]:
        return {"url": "https://login.test/signin", "title": "Sign in", "elements": []}

    async def call(self, tool: str, args: dict[str, Any]) -> object:
        self.calls.append((tool, args))
        if tool == "browser.where":
            return {"url": "https://www.login.test/home", "host": "www.login.test"}
        return {"hosts": []}

    async def frame(self) -> None:
        return None

    async def aclose(self) -> None:
        return None


@pytest.mark.parametrize("approve", [True, False])
async def test_the_agent_asks_the_owner_to_log_in(tmp_path: Path, approve: bool) -> None:
    # Even with change approvals off, a login handoff always asks the owner.
    settings = make_settings(tmp_path, approve_changes=False)
    hands = HandoffHands()
    llm = FakeLLM(
        tool_turn("ask_owner_to_log_in", {"reason": "the orders page needs an account"}),
        tool_turn("finish", {"result": "done"}),
    )
    executor = AgentExecutor(settings, llm.as_client(), hands=hands)  # pyright: ignore[reportArgumentType]
    store = TaskStore(settings.db_path)
    task = await store.create("Check my orders", caller="test")
    store.close()
    asked: list[ApprovalRequest] = []
    notes: list[str] = []

    async def report(note: str) -> None:
        notes.append(note)

    async def ask(request: ApprovalRequest) -> Decision:
        asked.append(request)
        return Decision.APPROVED if approve else Decision.DENIED

    assert await executor.run(task, report, ask) == "done"
    assert len(asked) == 1 and asked[0].action == "ask_owner_to_log_in"
    assert asked[0].summary.startswith("Log in on login.test for me")
    kept = [args for tool, args in hands.calls if tool == "browser.keep"]
    if approve:
        assert kept == [{"hosts": ["login.test", "www.login.test"]}]
        assert notes[0] == "You logged in on login.test, www.login.test"
    else:
        assert kept == []
    # Cookies are tidied at the end of every browser task.
    assert hands.calls[-1] == ("browser.tidy", {})


# --- the dashboard ---


@pytest.fixture
def dash(tmp_path: Path) -> Iterator[TestClient]:
    settings = make_settings(tmp_path, dashboard_password=SecretStr(PASSWORD))
    app = create_app(
        settings, executor=PlaceholderExecutor(0), notifier=LogNotifier(), llm=FakeLLM().as_client()
    )
    with TestClient(app, base_url=SITE) as client:
        yield client


def test_dashboard_browser_take_over(dash: TestClient) -> None:
    assert dash.get("/api/screen").status_code == 401
    assert dash.post("/api/login", json={"password": PASSWORD}).status_code == 200
    assert dash.get("/api/screen").json() == {"yours": False}
    act = {"op": "scroll", "dy": 100}
    assert dash.post("/api/screen/act", json=act).status_code == 409
    assert dash.post("/api/screen/take", json={"password": "not it at all"}).status_code == 401
    taken = dash.post("/api/screen/take", json={"password": PASSWORD})
    assert taken.status_code == 200 and taken.json()["yours"] is True
    assert dash.post("/api/screen/act", json=act).status_code == 200
    assert dash.post("/api/screen/act", json={"op": "click", "x": 2, "y": 0}).status_code == 422
    assert dash.post("/api/screen/act", json={"op": "eval"}).status_code == 422
    blocked = dash.post("/api/screen/act", json={"op": "goto", "url": "http://localhost:8000"})
    assert blocked.status_code == 400
    shot = dash.get("/api/screen/now.jpg")
    assert shot.status_code == 200 and shot.content[:2] == b"\xff\xd8"
    assert dash.post("/api/screen/give").json() == {"yours": False}
    assert dash.get("/api/logins").json() == {"hosts": []}
    assert dash.delete("/api/logins", params={"host": "login.test"}).json() == {"hosts": []}
