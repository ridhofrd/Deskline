"""The long-lived objects the web routes share, created once at startup."""

from __future__ import annotations

from dataclasses import dataclass

from openai import AsyncOpenAI

from deskline.config import Settings
from deskline.tasks import TaskStore
from deskline.worker import Worker


@dataclass
class Services:
    settings: Settings
    store: TaskStore
    llm: AsyncOpenAI
    worker: Worker
