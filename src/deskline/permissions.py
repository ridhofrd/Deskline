"""Risk levels for the agent's actions, and asking the owner before risky ones.

Every tool an executor offers has a risk level:
- READ looks at something (open a page, scroll, list a folder). It runs on its own.
- CHANGE changes something that can be undone (fill in a form field). It needs approval,
  unless the owner set APPROVE_CHANGES=false.
- SEND sends data out or can't be undone (submit a form, pay, send, run a command).
  It always needs approval.

Taint rule: once a task has read private data (shared files, terminal output), every action
that reaches the internet needs approval, even opening a page, because a prompt injection
could try to carry that data out in an address or a search. Executors call `policy.taint()`
when they read private data, and pass outbound=True for actions that reach the internet.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import StrEnum

from deskline.config import Settings


class Risk(StrEnum):
    READ = "read"
    CHANGE = "change"
    SEND = "send"


class Decision(StrEnum):
    APPROVED = "approved"
    DENIED = "denied"
    EXPIRED = "expired"  # nobody answered in time


@dataclass(frozen=True, slots=True)
class ApprovalRequest:
    """What the agent wants to do, in words the owner reads before deciding."""

    action: str  # the tool, e.g. "click"
    summary: str  # exact and specific: 'Click "Place order" on shop.example'
    risk: Risk


# Asks the owner and waits for the answer. Provided by the worker.
type AskOwner = Callable[[ApprovalRequest], Awaitable[Decision]]


@dataclass
class Policy:
    """Decides which actions need the owner's approval, for one task."""

    approve_changes: bool = True
    tainted: bool = field(default=False)

    @classmethod
    def from_settings(cls, settings: Settings) -> Policy:
        return cls(approve_changes=settings.approve_changes)

    def taint(self) -> None:
        self.tainted = True

    def needs_approval(self, risk: Risk, *, outbound: bool = False) -> bool:
        if outbound and self.tainted:
            return True
        if risk is Risk.READ:
            return False
        if risk is Risk.CHANGE:
            return self.approve_changes
        return True  # SEND, tainted or not


def declined_message(decision: Decision) -> str:
    """What the model is told when it may not go ahead."""
    if decision is Decision.EXPIRED:
        return (
            "not done: the owner didn't answer in time, so this action was declined. "
            "Don't try it again; finish with what is ready, or give up."
        )
    return (
        "not done: the owner declined this action. Don't try it again; "
        "find another way that doesn't need it, or finish with what is ready."
    )
