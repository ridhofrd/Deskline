"""Approvals: risk levels, the worker pausing for the owner, the browser asking, the dashboard."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi.testclient import TestClient
from playwright.async_api import BrowserContext, Route

from deskline.agent import AgentExecutor
from deskline.app import create_app
from deskline.config import Settings
from deskline.notify import LogNotifier
from deskline.permissions import ApprovalRequest, AskOwner, Decision, Policy, Risk
from deskline.tasks import Status, Task, TaskStore
from deskline.worker import ReportProgress, Worker
from tests.conftest import FakeLLM, make_settings, tool_turn
from tests.test_dashboard import SITE, dash_settings, logged_in

# --- the policy ---


def test_policy_levels() -> None:
    policy = Policy()
    assert not policy.needs_approval(Risk.READ)
    assert policy.needs_approval(Risk.CHANGE)
    assert policy.needs_approval(Risk.SEND)
    assert not Policy(approve_changes=False).needs_approval(Risk.CHANGE)
    assert Policy(approve_changes=False).needs_approval(Risk.SEND)


def test_taint_makes_every_outbound_action_ask() -> None:
    policy = Policy()
    assert not policy.needs_approval(Risk.READ, outbound=True)
    policy.taint()
    assert policy.needs_approval(Risk.READ, outbound=True)
    assert not policy.needs_approval(Risk.READ, outbound=False)


# --- the worker ---


class AskingExecutor:
    """Asks the owner once, then reports what was decided."""

    def __init__(self, work_seconds: float = 0) -> None:
        self.work_seconds = work_seconds
        self.decisions: list[Decision] = []

    async def run(self, task: Task, report: ReportProgress, ask: AskOwner | None = None) -> str:
        assert ask is not None
        decision = await ask(
            ApprovalRequest("click", 'Click "Place order" on shop.test', Risk.SEND)
        )
        self.decisions.append(decision)
        await asyncio.sleep(self.work_seconds)
        return f"owner said {decision}"

    async def aclose(self) -> None:
        return None


class Recorder:
    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send(self, text: str, notice: str | None = None, *, urgent: bool = False) -> None:
        self.sent.append(text)

    async def aclose(self) -> None:
        return None


async def until(check: Any) -> None:
    async with asyncio.timeout(5):
        while not await check():  # noqa: ASYNC110 (polling the store is simplest in tests)
            await asyncio.sleep(0.01)


async def start_worker(
    settings: Settings, executor: AskingExecutor, **kwargs: Any
) -> tuple[TaskStore, Worker, Recorder, asyncio.Task[None], Task]:
    store = TaskStore(settings.db_path)
    notes = Recorder()
    worker = Worker(store, executor, notes, **kwargs)
    runner = asyncio.create_task(worker.run_forever())
    task = await store.create("Order the kettle", caller="test")
    return store, worker, notes, runner, task


async def waiting_approval_id(store: TaskStore, task_id: int) -> int:
    async def is_waiting() -> bool:
        latest = await store.get(task_id)
        return latest is not None and latest.status == Status.WAITING

    await until(is_waiting)
    pending = await store.pending_approval(task_id)
    assert pending is not None
    return pending.id


async def finished(store: TaskStore, task_id: int) -> Task:
    async def done() -> bool:
        latest = await store.get(task_id)
        return latest is not None and latest.status in (Status.DONE, Status.FAILED)

    await until(done)
    latest = await store.get(task_id)
    assert latest is not None
    return latest


async def test_task_waits_for_the_owner_and_the_clock_stops(settings: Settings) -> None:
    executor = AskingExecutor()
    store, worker, notes, runner, task = await start_worker(settings, executor, task_timeout=0.2)
    try:
        approval_id = await waiting_approval_id(store, task.id)
        assert any("needs your OK" in text for text in notes.sent)
        await asyncio.sleep(0.4)  # longer than the time limit: waiting doesn't count
        assert await worker.decide(approval_id, approve=True)
        assert not await worker.decide(approval_id, approve=False)  # already answered

        done = await finished(store, task.id)
        assert done.status == Status.DONE
        assert done.result == "owner said approved"
        steps = [note for _, note in await store.steps(task.id)]
        assert steps[0].startswith("Asked for approval: Click")
        assert steps[1].startswith("Approved: Click")
    finally:
        runner.cancel()
        store.close()


async def test_declined_and_unanswered_actions(settings: Settings) -> None:
    executor = AskingExecutor()
    store, worker, _, runner, task = await start_worker(settings, executor, approval_timeout=0.1)
    try:
        await finished(store, task.id)  # nobody answers in time
        assert executor.decisions == [Decision.EXPIRED]
        approval = await store.get_approval(1)
        assert approval is not None and approval.status == "expired"

        second = await store.create("Order another kettle", caller="test")
        approval_id = await waiting_approval_id(store, second.id)
        await worker.decide(approval_id, approve=False)
        await finished(store, second.id)
        assert executor.decisions[-1] == Decision.DENIED
    finally:
        runner.cancel()
        store.close()


async def test_the_time_limit_still_applies_to_work(settings: Settings) -> None:
    executor = AskingExecutor(work_seconds=5)
    store, worker, _, runner, task = await start_worker(settings, executor, task_timeout=0.2)
    try:
        await worker.decide(await waiting_approval_id(store, task.id), approve=True)
        done = await finished(store, task.id)
        assert done.status == Status.FAILED
        assert "time limit" in done.result
    finally:
        runner.cancel()
        store.close()


async def test_stopping_a_waiting_task(settings: Settings) -> None:
    store, worker, _, runner, task = await start_worker(settings, AskingExecutor())
    try:
        approval_id = await waiting_approval_id(store, task.id)
        assert await store.cancel(task.id)
        worker.cancel_current(task.id)

        async def expired() -> bool:
            approval = await store.get_approval(approval_id)
            return approval is not None and approval.status == "expired"

        await until(expired)
        latest = await store.get(task.id)
        assert latest is not None and latest.status == Status.CANCELLED
    finally:
        runner.cancel()
        store.close()


async def test_restart_requeues_waiting_tasks_and_expires_their_approvals(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "t.db")
    task = await store.create("x", caller="test")
    await store.update(task.id, status=Status.WAITING)
    approval = await store.request_approval(task.id, "click", "Click", "send")

    assert await store.requeue_interrupted() == 1
    again = await store.get(task.id)
    assert again is not None and again.status == Status.QUEUED
    old = await store.get_approval(approval.id)
    assert old is not None and old.status == "expired"
    store.close()


# --- the browser ---

FORM = """<!doctype html><html><head><title>Contact</title></head><body>
<form action="/search"><input name="q" aria-label="Search"></form>
<form action="/contact" method="post">
<input name="name" aria-label="Your name"><button type="submit">Send message</button>
</form>
<a href="/about">About</a>
</body></html>"""


async def serve_form(context: BrowserContext) -> None:
    async def handle(route: Route) -> None:
        if urlsplit(route.request.url).path == "/":
            await route.fulfill(body=FORM, content_type="text/html")
        else:
            await route.fulfill(body="<p>ok</p>", content_type="text/html")

    await context.route("https://shop.test/**", handle)


async def run_browser(
    settings: Settings, llm: FakeLLM, ask: AskOwner | None
) -> tuple[str, list[str]]:
    store = TaskStore(settings.db_path)
    task = await store.create("Send the shop a message", caller="test")
    store.close()
    notes: list[str] = []

    async def report(note: str) -> None:
        notes.append(note)

    executor = AgentExecutor(settings, llm.as_client(), on_context=serve_form)
    try:
        result = await executor.run(task, report, ask)
        assert isinstance(result, str)
        return result, notes
    finally:
        await executor.aclose()


def tool_results(llm: FakeLLM) -> list[str]:
    last = llm.completions.requests[-1]["messages"]
    return [str(m["content"]) for m in last if m["role"] == "tool"]


async def test_browser_asks_before_filling_and_sending(settings: Settings) -> None:
    asked: list[ApprovalRequest] = []

    async def ask(request: ApprovalRequest) -> Decision:
        asked.append(request)
        return Decision.APPROVED if request.risk is Risk.CHANGE else Decision.DENIED

    llm = FakeLLM(
        tool_turn("goto", {"url": "https://shop.test/"}),
        tool_turn("type", {"id": 1, "text": "kettles"}),  # the search box: no approval
        tool_turn("type", {"id": 2, "text": "Ridho"}),  # a form field: change
        tool_turn("click", {"id": 3}),  # "Send message": send
        tool_turn("finish", {"result": "Filled in the form; the owner declined sending it."}),
    )
    result, notes = await run_browser(settings, llm, ask)

    assert result.startswith("Filled in")
    assert [(r.risk, r.summary) for r in asked] == [
        (Risk.CHANGE, 'Type "Ridho" into "Your name" on shop.test'),
        (Risk.SEND, 'Click "Send message" on shop.test'),
    ]
    results = tool_results(llm)
    assert results[2].startswith("typed into [2]")
    assert results[3].startswith("not done: the owner declined")
    assert notes[-2] == 'Not done: Click "Send message" on shop.test'


async def test_without_an_owner_to_ask_risky_actions_are_skipped(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, approve_changes=False)
    llm = FakeLLM(
        tool_turn("goto", {"url": "https://shop.test/"}),
        tool_turn("type", {"id": 2, "text": "Ridho"}),  # changes don't ask with this setting
        tool_turn("click", {"id": 3}),
        tool_turn("finish", {"result": "Ready to send."}),
    )
    _, notes = await run_browser(settings, llm, None)

    results = tool_results(llm)
    assert results[1].startswith("typed into [2]")
    assert results[2].startswith("not done: this action needs the owner's approval")
    assert notes[2].startswith("Skipped, needs approval: Click")


# --- the dashboard ---


def test_dashboard_shows_and_answers_approvals(tmp_path: Path) -> None:
    executor = AskingExecutor()
    app = create_app(
        dash_settings(tmp_path),
        executor=executor,
        notifier=LogNotifier(),
        llm=FakeLLM().as_client(),
    )
    with TestClient(app, base_url=SITE) as client:
        logged_in(client)
        task_id = client.post("/api/tasks", json={"description": "Order the kettle"}).json()["id"]

        deadline = time.monotonic() + 5
        while (task := client.get(f"/api/tasks/{task_id}").json())["status"] != "waiting":
            assert time.monotonic() < deadline
            time.sleep(0.02)
        approval = task["approval"]
        assert approval["summary"] == 'Click "Place order" on shop.test'
        assert approval["risk"] == "send"
        listed = next(t for t in client.get("/api/tasks").json() if t["id"] == task_id)
        assert listed["approval"]["id"] == approval["id"]

        url = f"/api/approvals/{approval['id']}"
        assert (
            client.post(
                url, json={"approve": True}, headers={"Origin": "https://evil.example"}
            ).status_code
            == 403
        )
        assert client.post(url, json={"approve": True}).status_code == 200
        assert client.post(url, json={"approve": False}).status_code == 409
        assert client.post("/api/approvals/999", json={"approve": True}).status_code == 404

        while (task := client.get(f"/api/tasks/{task_id}").json())["status"] != "done":
            assert time.monotonic() < deadline
            time.sleep(0.02)
        assert task["result"] == "owner said approved"
        assert task["approval"] is None


def test_approvals_need_a_session(tmp_path: Path) -> None:
    app = create_app(
        dash_settings(tmp_path),
        executor=AskingExecutor(),
        notifier=LogNotifier(),
        llm=FakeLLM().as_client(),
    )
    with TestClient(app, base_url=SITE) as client:
        assert client.post("/api/approvals/1", json={"approve": True}).status_code == 401
