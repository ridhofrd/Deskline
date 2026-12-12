"""Durable task store (SQLite), so a restart never loses work."""

from __future__ import annotations

import asyncio
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path


class Status(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"


ACTIVE = (Status.QUEUED, Status.RUNNING)

type _Fn[T] = Callable[[sqlite3.Connection], T]
# Told about every change: ("task", id) when a task is created or changed,
# ("step", id) when a line is added to its action log.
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
"""
_COLUMNS = "id, description, status, progress, result, caller, created_at, updated_at"
# Built from constants only; every value is passed as a ? parameter.
_SELECT = f"SELECT {_COLUMNS} FROM tasks"  # noqa: S608
_INSERT_COLUMNS = "description, status, caller, created_at, updated_at"
_INSERT = f"INSERT INTO tasks ({_INSERT_COLUMNS}) VALUES (?, ?, ?, ?, ?) RETURNING {_COLUMNS}"  # noqa: S608


def _row(row: tuple[object, ...]) -> Task:
    id_, desc, status, progress, result, caller, created, updated = row
    return Task(
        id=int(str(id_)),
        description=str(desc),
        status=Status(str(status)),
        progress=str(progress),
        result=str(result),
        caller=str(caller),
        created_at=float(str(created)),
        updated_at=float(str(updated)),
    )


class TaskStore:
    """Small async wrapper around SQLite. All writes go through one lock."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(_SCHEMA)
        self._lock = asyncio.Lock()
        self.changed = asyncio.Event()
        self._listeners: list[StoreListener] = []

    def close(self) -> None:
        self._conn.close()

    def add_listener(self, listener: StoreListener) -> None:
        self._listeners.append(listener)

    def _notify(self, kind: str, task_id: int) -> None:
        for listener in self._listeners:
            listener(kind, task_id)

    async def _run[T](self, fn: _Fn[T]) -> T:
        async with self._lock:
            return await asyncio.to_thread(fn, self._conn)

    async def create(self, description: str, caller: str) -> Task:
        now = time.time()

        def op(c: sqlite3.Connection) -> Task:
            cur = c.execute(_INSERT, (description, Status.QUEUED, caller, now, now))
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
                "UPDATE tasks SET status = ?, updated_at = ? WHERE id = ? AND status IN (?, ?)",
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
        """On startup, put tasks that were running when we stopped back in the queue."""
        now = time.time()

        def op(c: sqlite3.Connection) -> int:
            cur = c.execute(
                "UPDATE tasks SET status = ?, updated_at = ? WHERE status = ?",
                (Status.QUEUED, now, Status.RUNNING),
            )
            c.commit()
            return cur.rowcount

        return await self._run(op)
