"""Daily limits, so a stuck loop or a flood of requests can't run up a bill.

MAX_TASKS_PER_DAY counts tasks started in the last 24 hours. MAX_MODEL_CALLS_PER_DAY counts
requests to the language model (front desk and worker together) per local calendar day.
0 means no limit; the model calls are counted either way.
"""

from __future__ import annotations

import time

from deskline.config import Settings
from deskline.tasks import DAY, TaskStore


class LimitReached(Exception):
    """A daily limit was reached. The message is for the owner."""


class Usage:
    def __init__(self, settings: Settings, store: TaskStore) -> None:
        self._settings = settings
        self._store = store

    @staticmethod
    def today() -> str:
        return time.strftime("%Y-%m-%d")

    async def model_call(self) -> None:
        """Count a model request, or raise LimitReached if today's limit is used up."""
        limit = self._settings.max_model_calls_per_day
        if not await self._store.use_model_call(self.today(), limit):
            raise LimitReached(
                f"today's limit of {limit} model requests is used up (MAX_MODEL_CALLS_PER_DAY)"
            )

    async def check_new_task(self) -> None:
        limit = self._settings.max_tasks_per_day
        if limit and await self._store.tasks_since(time.time() - DAY) >= limit:
            raise LimitReached(f"the limit of {limit} tasks a day is reached (MAX_TASKS_PER_DAY)")

    async def summary(self) -> dict[str, int]:
        return {
            "model_calls_today": await self._store.model_calls_on(self.today()),
            "max_model_calls_per_day": self._settings.max_model_calls_per_day,
            "tasks_last_day": await self._store.tasks_since(time.time() - DAY),
            "max_tasks_per_day": self._settings.max_tasks_per_day,
        }
