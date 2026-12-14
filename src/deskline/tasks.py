"""Durable task store (SQLite), so a restart never loses work."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

log = logging.getLogger(__name__)
DAY = 24 * 60 * 60


class Status(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    WAITING = "waiting"  # paused until the owner approves or declines an action
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"


ACTIVE = (Status.QUEUED, Status.RUNNING, Status.WAITING)

type _Fn[T] = Callable[[sqlite3.Connection], T]
# Told about every change: ("task", id) when a task is created or changed,
# ("step", id) when a line is added to its action log, ("approval", id) when one of its
# approvals is requested or decided.
type StoreListener = Callable[[str, int], None]


@dataclass(frozen=True, slots=True)
class Task:
    id: int
    description: str
    status: Status
    progress: str
    result: str
    caller: str
    created_at: float
    updated_at: float
    apps: tuple[str, ...] = ("browser",)  # the apps the agent may use for this task


_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    description TEXT    NOT NULL,
    status      TEXT    NOT NULL,
    progress    TEXT    NOT NULL DEFAULT '',
    result      TEXT    NOT NULL DEFAULT '',
    caller      TEXT    NOT NULL DEFAULT '',
    created_at  REAL    NOT NULL,
    updated_at  REAL    NOT NULL
);
CREATE TABLE IF NOT EXISTS task_steps (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES tasks(id),
    at      REAL    NOT NULL,
    note    TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS task_steps_by_task ON task_steps (task_id, id);
CREATE TABLE IF NOT EXISTS approvals (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id    INTEGER NOT NULL REFERENCES tasks(id),
    action     TEXT    NOT NULL,
    summary    TEXT    NOT NULL,
    risk       TEXT    NOT NULL,
    status     TEXT    NOT NULL,
    created_at REAL    NOT NULL,
    decided_at REAL
);
CREATE INDEX IF NOT EXISTS approvals_by_task ON approvals (task_id, id);
CREATE TABLE IF NOT EXISTS usage (
    day         TEXT    PRIMARY KEY,
    model_calls INTEGER NOT NULL
);
"""
_APPROVAL_COLUMNS = "id, task_id, action, summary, risk, status, created_at, decided_at"
_SELECT_APPROVAL = f"SELECT {_APPROVAL_COLUMNS} FROM approvals"  # noqa: S608
_INSERT_APPROVAL = (
    "INSERT INTO approvals (task_id, action, summary, risk, status, created_at)"  # noqa: S608
    f" VALUES (?, ?, ?, ?, ?, ?) RETURNING {_APPROVAL_COLUMNS}"
)
_DECIDE_APPROVAL = (
    "UPDATE approvals SET status = ?, decided_at = ? WHERE id = ? AND status = ?"  # noqa: S608
    f" RETURNING {_APPROVAL_COLUMNS}"
)
_COLUMNS = "id, description, status, progress, result, caller, created_at, updated_at, apps"
# Built from constants only; every value is passed as a ? parameter.
_SELECT = f"SELECT {_COLUMNS} FROM tasks"  # noqa: S608
_INSERT_COLUMNS = "description, status, caller, created_at, updated_at, apps"
_INSERT = f"INSERT INTO tasks ({_INSERT_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?) RETURNING {_COLUMNS}"  # noqa: S608


def _row(row: tuple[object, ...]) -> Task:
    id_, desc, status, progress, result, caller, created, updated, apps = row
    return Task(
        id=int(str(id_)),
        description=str(desc),
        status=Status(str(status)),
        progress=str(progress),
        result=str(result),
        caller=str(caller),
        created_at=float(str(created)),
        updated_at=float(str(updated)),
        apps=tuple(a for a in str(apps).split(",") if a) or ("browser",),
    )


@dataclass(frozen=True, slots=True)
class Approval:
    """An action the agent asked the owner to approve. status is "pending" until decided."""

    id: int
    task_id: int
    action: str
    summary: str
    risk: str
    status: str
    created_at: float
    decided_at: float | None


PENDING = "pending"


def _approval(row: tuple[object, ...]) -> Approval:
    id_, task_id, action, summary, risk, status, created, decided = row
    return Approval(
        id=int(str(id_)),
        task_id=int(str(task_id)),
        action=str(action),
        summary=str(summary),
        risk=str(risk),
        status=str(status),
        created_at=float(str(created)),
        decided_at=None if decided is None else float(str(decided)),
    )


def _delete_tasks(c: sqlite3.Connection, ids: list[int]) -> None:
    rows = [(i,) for i in ids]
    c.executemany("DELETE FROM task_steps WHERE task_id = ?", rows)
    c.executemany("DELETE FROM approvals WHERE task_id = ?", rows)
    c.executemany("DELETE FROM tasks WHERE id = ?", rows)


class TaskStore:
    """Small async wrapper around SQLite. All writes go through one lock."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        # Deleted history is overwritten on disk, not just marked free.
        self._conn.execute("PRAGMA secure_delete=ON")
        self._conn.executescript(_SCHEMA)
        columns = {row[1] for row in self._conn.execute("PRAGMA table_info(tasks)")}
        if "apps" not in columns:  # databases from before apps existed
            self._conn.execute("ALTER TABLE tasks ADD COLUMN apps TEXT NOT NULL DEFAULT 'browser'")
            self._conn.commit()
        self._lock = asyncio.Lock()
        self.changed = asyncio.Event()
        self._listeners: list[StoreListener] = []

    def close(self) -> None:
        self._conn.close()

    async def aclose(self) -> None:
        """Close once any operation in progress has finished."""
        async with self._lock:
            self._conn.close()

    def add_listener(self, listener: StoreListener) -> None:
        self._listeners.append(listener)

    def _notify(self, kind: str, task_id: int) -> None:
        for listener in self._listeners:
            listener(kind, task_id)

    async def _run[T](self, fn: _Fn[T]) -> T:
        async with self._lock:
            job = asyncio.ensure_future(asyncio.to_thread(fn, self._conn))
            try:
                return await asyncio.shield(job)
            except asyncio.CancelledError:
                # A cancelled caller doesn't stop the thread. Hold the lock until the SQL has
                # finished, so nothing else (least of all close()) touches the connection
                # while it runs.
                while not job.done():
                    with contextlib.suppress(asyncio.CancelledError):
                        await asyncio.wait({job})
                raise

    async def create(
        self, description: str, caller: str, apps: tuple[str, ...] = ("browser",)
    ) -> Task:
        now = time.time()
        app_list = ",".join(dict.fromkeys(apps)) or "browser"

        def op(c: sqlite3.Connection) -> Task:
            cur = c.execute(_INSERT, (description, Status.QUEUED, caller, now, now, app_list))
            row = cur.fetchone()
            c.commit()
            return _row(row)

        task = await self._run(op)
        self.changed.set()
        self._notify("task", task.id)
        return task

    async def get(self, task_id: int) -> Task | None:
        def op(c: sqlite3.Connection) -> Task | None:
            row = c.execute(_SELECT + " WHERE id = ?", (task_id,)).fetchone()
            return _row(row) if row else None

        return await self._run(op)

    async def recent(self, limit: int = 5) -> list[Task]:
        def op(c: sqlite3.Connection) -> list[Task]:
            rows = c.execute(_SELECT + " ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
            return [_row(r) for r in rows]

        return await self._run(op)

    async def next_queued(self) -> Task | None:
        def op(c: sqlite3.Connection) -> Task | None:
            row = c.execute(
                _SELECT + " WHERE status = ? ORDER BY id LIMIT 1", (Status.QUEUED,)
            ).fetchone()
            return _row(row) if row else None

        return await self._run(op)

    async def update(
        self,
        task_id: int,
        *,
        status: Status | None = None,
        progress: str | None = None,
        result: str | None = None,
    ) -> None:
        now = time.time()

        def op(c: sqlite3.Connection) -> None:
            c.execute(
                "UPDATE tasks SET status = COALESCE(?, status), progress = COALESCE(?, progress),"
                " result = COALESCE(?, result), updated_at = ? WHERE id = ?",
                (status, progress, result, now, task_id),
            )
            c.commit()

        await self._run(op)
        self.changed.set()
        self._notify("task", task_id)

    async def add_step(self, task_id: int, note: str) -> None:
        """Append to a task's action log."""
        now = time.time()

        def op(c: sqlite3.Connection) -> None:
            c.execute(
                "INSERT INTO task_steps (task_id, at, note) VALUES (?, ?, ?)", (task_id, now, note)
            )
            c.commit()

        await self._run(op)
        self._notify("step", task_id)

    async def steps(self, task_id: int) -> list[tuple[float, str]]:
        """A task's action log, oldest first, as (unix time, note)."""

        def op(c: sqlite3.Connection) -> list[tuple[float, str]]:
            rows = c.execute(
                "SELECT at, note FROM task_steps WHERE task_id = ? ORDER BY id", (task_id,)
            ).fetchall()
            return [(float(at), str(note)) for at, note in rows]

        return await self._run(op)

    async def cancel(self, task_id: int) -> bool:
        """Mark an active task cancelled. Returns False if it was already finished."""
        now = time.time()

        def op(c: sqlite3.Connection) -> bool:
            cur = c.execute(
                "UPDATE tasks SET status = ?, updated_at = ? WHERE id = ? AND status IN (?, ?, ?)",
                (Status.CANCELLED, now, task_id, *ACTIVE),
            )
            c.commit()
            return cur.rowcount > 0

        ok = await self._run(op)
        self.changed.set()
        if ok:
            self._notify("task", task_id)
        return ok

    async def requeue_interrupted(self) -> int:
        """On startup, put tasks that were running when we stopped back in the queue.

        Approvals still pending from before the restart can't be answered any more: the
        task starts again from the beginning and will ask again if it needs to.
        """
        now = time.time()

        def op(c: sqlite3.Connection) -> int:
            c.execute(
                "UPDATE approvals SET status = 'expired', decided_at = ? WHERE status = ?",
                (now, PENDING),
            )
            cur = c.execute(
                "UPDATE tasks SET status = ?, updated_at = ? WHERE status IN (?, ?)",
                (Status.QUEUED, now, Status.RUNNING, Status.WAITING),
            )
            c.commit()
            return cur.rowcount

        return await self._run(op)

    async def delete(self, task_id: int) -> bool:
        """Delete a finished task with its log and approvals. False if missing or active."""

        def op(c: sqlite3.Connection) -> bool:
            row = c.execute("SELECT status FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None or Status(str(row[0])) in ACTIVE:
                return False
            _delete_tasks(c, [task_id])
            c.commit()
            return True

        ok = await self._run(op)
        if ok:
            self._notify("task", task_id)
        return ok

    async def prune(self, older_than: float) -> int:
        """Delete finished tasks last changed before this unix time. Returns how many."""

        def op(c: sqlite3.Connection) -> int:
            rows = c.execute(
                "SELECT id FROM tasks WHERE updated_at < ? AND status NOT IN (?, ?, ?)",
                (older_than, *ACTIVE),
            ).fetchall()
            ids = [int(r[0]) for r in rows]
            _delete_tasks(c, ids)
            c.commit()
            return len(ids)

        count = await self._run(op)
        if count:
            self._notify("task", 0)  # 0: several tasks changed; viewers reload the list
        return count

    # --- approvals ---

    async def request_approval(
        self, task_id: int, action: str, summary: str, risk: str
    ) -> Approval:
        now = time.time()

        def op(c: sqlite3.Connection) -> Approval:
            cur = c.execute(_INSERT_APPROVAL, (task_id, action, summary, risk, PENDING, now))
            row = cur.fetchone()
            c.commit()
            return _approval(row)

        approval = await self._run(op)
        self._notify("approval", task_id)
        return approval

    async def decide(self, approval_id: int, status: str) -> Approval | None:
        """Record the answer to a pending approval. None if it was already decided."""
        now = time.time()

        def op(c: sqlite3.Connection) -> Approval | None:
            row = c.execute(_DECIDE_APPROVAL, (status, now, approval_id, PENDING)).fetchone()
            c.commit()
            return _approval(row) if row else None

        approval = await self._run(op)
        if approval is not None:
            self._notify("approval", approval.task_id)
        return approval

    async def get_approval(self, approval_id: int) -> Approval | None:
        def op(c: sqlite3.Connection) -> Approval | None:
            row = c.execute(_SELECT_APPROVAL + " WHERE id = ?", (approval_id,)).fetchone()
            return _approval(row) if row else None

        return await self._run(op)

    async def use_model_call(self, day: str, limit: int) -> bool:
        """Count one model request on `day`. False (and not counted) if it would pass limit."""

        def op(c: sqlite3.Connection) -> bool:
            row = c.execute("SELECT model_calls FROM usage WHERE day = ?", (day,)).fetchone()
            used = int(row[0]) if row else 0
            if limit and used >= limit:
                return False
            c.execute(
                "INSERT INTO usage (day, model_calls) VALUES (?, 1) "
                "ON CONFLICT(day) DO UPDATE SET model_calls = model_calls + 1",
                (day,),
            )
            c.commit()
            return True

        return await self._run(op)

    async def model_calls_on(self, day: str) -> int:
        def op(c: sqlite3.Connection) -> int:
            row = c.execute("SELECT model_calls FROM usage WHERE day = ?", (day,)).fetchone()
            return int(row[0]) if row else 0

        return await self._run(op)

    async def tasks_since(self, since: float) -> int:
        """How many tasks were created after `since` (a Unix time), deleted ones excepted."""

        def op(c: sqlite3.Connection) -> int:
            row = c.execute("SELECT COUNT(*) FROM tasks WHERE created_at > ?", (since,)).fetchone()
            return int(row[0])

        return await self._run(op)

    async def pending_approvals(self) -> list[Approval]:
        """Every approval still waiting for the owner, oldest first."""

        def op(c: sqlite3.Connection) -> list[Approval]:
            rows = c.execute(
                _SELECT_APPROVAL + " WHERE status = ? ORDER BY id", (PENDING,)
            ).fetchall()
            return [_approval(r) for r in rows]

        return await self._run(op)

    async def pending_approval(self, task_id: int) -> Approval | None:
        """The approval a task is waiting on, if any."""

        def op(c: sqlite3.Connection) -> Approval | None:
            row = c.execute(
                _SELECT_APPROVAL + " WHERE task_id = ? AND status = ? ORDER BY id DESC LIMIT 1",
                (task_id, PENDING),
            ).fetchone()
            return _approval(row) if row else None

        return await self._run(op)


async def keep_history(store: TaskStore, days: int, every: float = DAY) -> None:
    """Delete finished tasks older than `days`, now and then once every `every` seconds."""
    while True:
        count = await store.prune(time.time() - days * DAY)
        if count:
            log.info("deleted %d task(s) older than %d days", count, days)
        await asyncio.sleep(every)
