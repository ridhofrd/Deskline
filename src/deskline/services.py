"""The long-lived objects the web routes share, created once at startup."""

from __future__ import annotations

from dataclasses import dataclass

from openai import AsyncOpenAI

from deskline.config import Settings
from deskline.hands import Hands
from deskline.mcp_app import McpCatalog
from deskline.takeover import TakeOver
from deskline.tasks import TaskStore
from deskline.usage import Usage
from deskline.worker import Worker


@dataclass
class Services:
    settings: Settings
    store: TaskStore
    llm: AsyncOpenAI
    worker: Worker
    hands: Hands  # for the dashboard's files and terminal
    takeover: TakeOver
    usage: Usage
    catalog: McpCatalog
