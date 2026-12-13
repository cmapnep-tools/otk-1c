"""Cancellation belongs to a single gate, including copied worker contexts."""
from collections.abc import Callable
from contextvars import ContextVar

active: ContextVar[Callable[[], None] | None] = ContextVar("gate_cancel", default=None)


def checkpoint() -> None:
    check = active.get()
    if check is not None:
        check()
