"""Deleting tasks by hand and after KEEP_HISTORY_DAYS."""

from __future__ import annotations

import asyncio
import contextlib
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from deskline.app import create_app
from deskline.notify import LogNotifier
from deskline.tasks import DAY, Status, TaskStore, keep_history
from tests.conftest import FakeLLM, make_settings
from tests.test_approvals import AskingExecutor
from tests.test_dashboard import SITE, client_for, dash_settings, logged_in


async def finished_task(store: TaskStore, description: str) -> int:
    task = await store.create(description, caller="+1")
    await store.add_step(task.id, "Opened example.com")
    approval = await store.request_approval(task.id, "click", "Click Send", "send")
    await store.decide(approval.id, "approved")
    await store.update(task.id, status=Status.DONE, result="ok")
    return task.id


async def test_delete_removes_the_task_its_log_and_approvals(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "t.db")
    events: list[tuple[str, int]] = []
    store.add_listener(lambda kind, task_id: events.append((kind, task_id)))
    keep = await finished_task(store, "keep me")
    gone = await finished_task(store, "delete me")
    active = await store.create("still queued", caller="+1")

    assert await store.delete(gone)
    assert events[-1] == ("task", gone)
    assert await store.get(gone) is None
    assert await store.steps(gone) == []
    assert not await store.delete(gone)  # already gone
    assert not await store.delete(active.id)  # active tasks must be stopped first
    assert await store.get(active.id) is not None
    assert len(await store.steps(keep)) == 1
    await store.aclose()


async def test_prune_deletes_only_old_finished_tasks(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "t.db")
    old = await finished_task(store, "old")
    old_but_running = await store.create("old but running", caller="+1")
    await store.update(old_but_running.id, status=Status.RUNNING)
    cutoff = time.time() + 1
    assert await store.prune(cutoff) == 1
    assert await store.get(old) is None
    assert await store.get(old_but_running.id) is not None

    recent = await finished_task(store, "recent")
    assert await store.prune(time.time() - DAY) == 0
    assert await store.get(recent) is not None
    await store.aclose()


async def test_keep_history_runs_now_and_then_again(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "t.db")
    first = await finished_task(store, "first")
    # Days in the past are measured from now; a negative day count puts the cutoff ahead.
    loop = asyncio.create_task(keep_history(store, days=-1, every=0.05))
    with contextlib.suppress(TimeoutError):
        async with asyncio.timeout(2):
            while await store.get(first) is not None:  # noqa: ASYNC110
                await asyncio.sleep(0.01)
    second = await finished_task(store, "second")
    async with asyncio.timeout(2):
        while await store.get(second) is not None:  # noqa: ASYNC110
            await asyncio.sleep(0.01)
    loop.cancel()
    await asyncio.gather(loop, return_exceptions=True)
    await store.aclose()


def test_keep_history_days_must_not_be_negative(tmp_path: Path) -> None:
    with pytest.raises(ValidationError):
        make_settings(tmp_path, keep_history_days=-1)


def test_dashboard_deletes_finished_tasks(tmp_path: Path) -> None:
    with client_for(dash_settings(tmp_path)) as client:
        logged_in(client)
        task_id = client.post("/api/tasks", json={"description": "Find a kettle"}).json()["id"]
        deadline = time.monotonic() + 5
        while client.get(f"/api/tasks/{task_id}").json()["status"] != "done":
            assert time.monotonic() < deadline
            time.sleep(0.02)

        url = f"/api/tasks/{task_id}"
        assert client.delete(url, headers={"Origin": "https://evil.example"}).status_code == 403
        assert client.delete(url).status_code == 200
        assert client.get(url).status_code == 404
        assert client.delete(url).status_code == 404
        assert all(t["id"] != task_id for t in client.get("/api/tasks").json())


def test_dashboard_refuses_to_delete_an_active_task(tmp_path: Path) -> None:
    app = create_app(
        dash_settings(tmp_path),
        executor=AskingExecutor(),
        notifier=LogNotifier(),
        llm=FakeLLM().as_client(),
    )
    with TestClient(app, base_url=SITE) as client:
        logged_in(client)
        task_id = client.post("/api/tasks", json={"description": "Order"}).json()["id"]
        assert client.delete(f"/api/tasks/{task_id}").status_code == 409
        assert client.post(f"/api/tasks/{task_id}/stop").json()["stopped"] is True
        assert client.delete(f"/api/tasks/{task_id}").status_code == 200


def test_deleting_needs_a_session(tmp_path: Path) -> None:
    with client_for(dash_settings(tmp_path)) as client:
        assert client.delete("/api/tasks/1").status_code == 401
