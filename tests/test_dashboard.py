"""The web dashboard: login, sessions, task API, stop button and live updates."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from pydantic import SecretStr

from deskline.app import create_app
from deskline.auth import MAX_FAILURES, SESSION_COOKIE, SESSION_SECONDS, DashboardAuth, Login
from deskline.config import Settings
from deskline.live import LiveFeed
from deskline.notify import LogNotifier
from deskline.tasks import TaskStore
from deskline.worker import PlaceholderExecutor
from tests.conftest import FakeLLM, make_settings

PASSWORD = "correct horse battery"
SITE = "https://deskline.example"


def dash_settings(tmp_path: Path, **overrides: Any) -> Settings:
    return make_settings(tmp_path, dashboard_password=SecretStr(PASSWORD), **overrides)


def client_for(settings: Settings, step_seconds: float = 0) -> TestClient:
    app = create_app(
        settings,
        executor=PlaceholderExecutor(step_seconds=step_seconds),
        notifier=LogNotifier(),
        llm=FakeLLM().as_client(),
    )
    # https, so the browser-side rules for Secure cookies apply as they would in real use.
    return TestClient(app, base_url=SITE)


def logged_in(client: TestClient) -> TestClient:
    assert client.post("/api/login", json={"password": PASSWORD}).status_code == 200
    return client


# --- turning it on ---


def test_dashboard_is_off_without_a_password(tmp_path: Path) -> None:
    with client_for(make_settings(tmp_path)) as client:
        assert client.get("/api/me").json()["enabled"] is False
        assert client.post("/api/login", json={"password": ""}).status_code == 429
        assert client.get("/api/tasks").status_code == 401


def test_short_password_keeps_it_off(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, dashboard_password=SecretStr("short"))
    assert DashboardAuth(settings).enabled is False


# --- login and sessions ---


def test_login_sets_a_locked_down_cookie(tmp_path: Path) -> None:
    with client_for(dash_settings(tmp_path)) as client:
        assert client.get("/api/tasks").status_code == 401
        res = client.post("/api/login", json={"password": PASSWORD})
        assert res.status_code == 200
        cookie = res.headers["set-cookie"].lower()
        assert SESSION_COOKIE in cookie
        assert "httponly" in cookie and "samesite=strict" in cookie and "secure" in cookie
        assert client.get("/api/me").json()["logged_in"] is True
        assert client.get("/api/tasks").status_code == 200


def test_wrong_password_is_refused(tmp_path: Path) -> None:
    with client_for(dash_settings(tmp_path)) as client:
        assert client.post("/api/login", json={"password": "nope"}).status_code == 401
        assert client.get("/api/tasks").status_code == 401


def test_logout_ends_the_session(tmp_path: Path) -> None:
    with client_for(dash_settings(tmp_path)) as client:
        logged_in(client)
        client.post("/api/logout")
        assert client.get("/api/tasks").status_code == 401


def test_lockout_after_repeated_failures(tmp_path: Path) -> None:
    auth = DashboardAuth(dash_settings(tmp_path))
    for _ in range(MAX_FAILURES):
        assert auth.login("guess", now=1000.0) is Login.WRONG
    # Even the right password is refused while locked, until the window has passed.
    assert auth.login(PASSWORD, now=1001.0) is Login.LOCKED
    assert auth.login(PASSWORD, now=1000.0 + 16 * 60) is Login.OK


def test_sessions_expire_and_cannot_be_forged(tmp_path: Path) -> None:
    auth = DashboardAuth(dash_settings(tmp_path))
    token = auth.issue(now=1000.0)
    assert auth.session_is_valid(token, now=1001.0)
    assert not auth.session_is_valid(token, now=1000.0 + SESSION_SECONDS + 1)
    expires, nonce, signature = token.split(".")
    forged = f"{int(expires) + 10**6}.{nonce}.{signature}"
    assert not auth.session_is_valid(forged, now=1001.0)
    assert not auth.session_is_valid("garbage", now=1001.0)


def test_changing_the_password_logs_everyone_out(tmp_path: Path) -> None:
    token = DashboardAuth(dash_settings(tmp_path)).issue()
    changed = make_settings(tmp_path, dashboard_password=SecretStr("another long password"))
    assert not DashboardAuth(changed).session_is_valid(token)


def test_other_websites_cannot_send_commands(tmp_path: Path) -> None:
    with client_for(dash_settings(tmp_path)) as client:
        logged_in(client)
        res = client.post(
            "/api/tasks", json={"description": "x"}, headers={"Origin": "https://evil.example"}
        )
        assert res.status_code == 403
        ok = client.post("/api/tasks", json={"description": "x"}, headers={"Origin": SITE})
        assert ok.status_code == 200


# --- tasks ---


def test_start_follow_and_stop_a_task(tmp_path: Path) -> None:
    with client_for(dash_settings(tmp_path), step_seconds=30) as client:
        logged_in(client)
        task = client.post("/api/tasks", json={"description": "  find a kettle  "}).json()
        assert task["description"] == "find a kettle"

        deadline = time.monotonic() + 5
        while client.get(f"/api/tasks/{task['id']}").json()["status"] != "running":
            assert time.monotonic() < deadline, "the worker never picked the task up"
            time.sleep(0.02)
        detail = client.get(f"/api/tasks/{task['id']}").json()
        assert detail["steps"][0]["note"] == "Reading the request"

        res = client.post(f"/api/tasks/{task['id']}/stop").json()
        assert res == {"stopped": True, "status": "cancelled"}
        assert client.get(f"/api/tasks/{task['id']}").json()["status"] == "cancelled"
        again = client.post(f"/api/tasks/{task['id']}/stop").json()
        assert again["stopped"] is False


def test_task_validation(tmp_path: Path) -> None:
    with client_for(dash_settings(tmp_path)) as client:
        logged_in(client)
        assert client.post("/api/tasks", json={"description": "   "}).status_code == 422
        assert client.post("/api/tasks", json={"description": "x" * 2001}).status_code == 422
        assert client.get("/api/tasks/999").status_code == 404


# --- page and headers ---


def test_page_and_static_files_have_strict_headers(tmp_path: Path) -> None:
    with client_for(dash_settings(tmp_path)) as client:
        page = client.get("/")
        assert page.status_code == 200 and "dashboard.js" in page.text
        csp = page.headers["content-security-policy"]
        assert "script-src 'self'" in csp and "frame-ancestors 'none'" in csp
        assert page.headers["x-frame-options"] == "DENY"
        assert client.get("/static/dashboard.js").status_code == 200
        assert client.get("/static/../config.py").status_code == 404
        assert client.get("/static/session.key").status_code == 404


def test_frame_and_events_need_a_session(tmp_path: Path) -> None:
    with client_for(dash_settings(tmp_path)) as client:
        assert client.get("/api/frame.jpg").status_code == 401
        assert client.get("/api/events").status_code == 401
        logged_in(client)
        assert client.get("/api/frame.jpg").status_code == 204  # nothing on screen yet


# --- live feed ---


async def test_feed_delivers_events_and_drops_the_oldest_for_slow_viewers() -> None:
    feed = LiveFeed()
    assert not feed.watching
    with feed.subscribe() as queue:
        assert feed.watching
        for i in range(100):
            feed.on_store("task", i)
        assert queue.qsize() == 64
        assert queue.get_nowait() == {"type": "task", "task_id": 36}
        feed.put_frame(7, b"\xff\xd8jpeg")
    assert not feed.watching
    assert feed.frame == b"\xff\xd8jpeg" and feed.frame_seq == 1 and feed.frame_task == 7


async def test_store_announces_changes(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "t.sqlite3")
    seen: list[tuple[str, int]] = []
    store.add_listener(lambda kind, task_id: seen.append((kind, task_id)))
    task = await store.create("x", caller="c")
    await store.add_step(task.id, "did a thing")
    await store.cancel(task.id)
    await store.cancel(task.id)  # already cancelled: nothing new to announce
    store.close()
    assert seen == [("task", task.id), ("step", task.id), ("task", task.id)]
