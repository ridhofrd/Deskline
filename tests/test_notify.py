"""Push notices through ntfy: short, content-free, and never leaking the topic."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr, ValidationError

from deskline.config import Settings
from deskline.notify import LogNotifier, MultiNotifier, NtfyNotifier, make_notifier
from deskline.tasks import TaskStore
from deskline.worker import Worker
from tests.conftest import make_settings
from tests.test_approvals import AskingExecutor, until

TOPIC = "dl_" + "a1b2c3d4" * 4


class Ntfy:
    """A fake ntfy server that records what it was sent."""

    def __init__(self, status: int = 200) -> None:
        self.requests: list[httpx.Request] = []
        self.status = status

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(self.status)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handler))


def ntfy_settings(tmp_path: Path) -> Settings:
    return make_settings(tmp_path, ntfy_topic=SecretStr(TOPIC))


async def test_ntfy_sends_only_the_notice(tmp_path: Path) -> None:
    server = Ntfy()
    settings = make_settings(
        tmp_path, ntfy_topic=SecretStr(TOPIC), dashboard_url="https://me.example.ts.net"
    )
    notifier = NtfyNotifier(settings, server.client())

    await notifier.send("Done, task 3 (pay the electricity bill): paid", None)
    assert server.requests == []  # nothing without a notice

    await notifier.send(
        "Task 4 needs your OK: pay Rp 250.000", "Task 4 needs your OK.", urgent=True
    )
    [request] = server.requests
    assert str(request.url) == f"https://ntfy.sh/{TOPIC}"
    assert request.content == b"Task 4 needs your OK."
    assert request.headers["Priority"] == "high"
    assert request.headers["Click"] == "https://me.example.ts.net"
    assert "Authorization" not in request.headers
    await notifier.aclose()


async def test_ntfy_token_and_own_server(tmp_path: Path) -> None:
    server = Ntfy()
    settings = make_settings(
        tmp_path,
        ntfy_topic=SecretStr(TOPIC),
        ntfy_server="https://ntfy.example/",
        ntfy_token=SecretStr("tk_secret"),
    )
    await NtfyNotifier(settings, server.client()).send("full", "Task 1 is done.")
    [request] = server.requests
    assert str(request.url) == f"https://ntfy.example/{TOPIC}"
    assert request.headers["Authorization"] == "Bearer tk_secret"
    assert request.headers["Priority"] == "default"


async def test_ntfy_failure_is_logged_without_the_topic(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    notifier = NtfyNotifier(ntfy_settings(tmp_path), Ntfy(status=500).client())
    with caplog.at_level(logging.WARNING):
        await notifier.send("full", "Task 1 is done.")  # must not raise
    assert "ntfy notice failed" in caplog.text
    assert TOPIC not in caplog.text


def test_topic_must_be_long_and_plain(tmp_path: Path) -> None:
    for bad in ("short", "has/slash" + "x" * 30, "x" * 65):
        with pytest.raises(ValidationError):
            make_settings(tmp_path, ntfy_topic=SecretStr(bad))
    assert make_settings(tmp_path).ntfy_topic.get_secret_value() == ""


def test_make_notifier_adds_ntfy_next_to_the_log(tmp_path: Path) -> None:
    assert isinstance(make_notifier(make_settings(tmp_path)), LogNotifier)
    notifier = make_notifier(make_settings(tmp_path, ntfy_topic=SecretStr(TOPIC)))
    assert isinstance(notifier, MultiNotifier)
    kinds = [type(c) for c in notifier.channels]
    assert kinds == [LogNotifier, NtfyNotifier]


async def test_worker_notices_carry_no_task_text(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "t.db")
    log = LogNotifier()
    worker = Worker(store, AskingExecutor(work_seconds=0), log, approval_timeout=5)
    runner = asyncio.create_task(worker.run_forever())
    task = await store.create("Order the kettle from shop.test", caller="+1")

    async def asked() -> bool:
        return (await store.pending_approval(task.id)) is not None

    await until(asked)
    approval = await store.pending_approval(task.id)
    assert approval is not None
    await worker.decide(approval.id, approve=True)

    async def finished() -> bool:
        return len(log.notices) == 2

    await until(finished)
    runner.cancel()
    await asyncio.gather(runner, return_exceptions=True)
    await store.aclose()

    assert log.notices == [
        f"Task {task.id} needs your OK. Open the dashboard to answer.",
        f"Task {task.id} is done.",
    ]
    assert all("kettle" not in n and "shop.test" not in n for n in log.notices)
    assert any("kettle" in text for text in log.sent)  # the full text still goes to SMS/log
