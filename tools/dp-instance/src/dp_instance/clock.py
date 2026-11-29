"""The time dp-instance's waits and leases read, called through this module so a test can move it."""

from __future__ import annotations

import threading
import time


def now() -> float:
    return time.time()


def monotonic() -> float:
    return time.monotonic()


def sleep(seconds: float) -> None:
    time.sleep(seconds)


def wait(event: threading.Event, seconds: float) -> bool:
    """Wait up to ``seconds`` for ``event``; whether it was set."""
    return event.wait(seconds)
