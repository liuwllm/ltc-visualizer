"""SIGINT/SIGTERM handling shared by the fetcher and the poller."""

from __future__ import annotations

import logging
import signal
import threading

log = logging.getLogger(__name__)


class Shutdown:
    """Set on SIGINT/SIGTERM; offers a sleep that wakes up on it."""

    def __init__(self):
        self._event = threading.Event()
        signal.signal(signal.SIGINT, self._stop)
        signal.signal(signal.SIGTERM, self._stop)

    @property
    def stopping(self) -> bool:
        return self._event.is_set()

    def _stop(self, *_) -> None:
        if not self.stopping:
            log.info("Shutting down after the current step")
        self._event.set()

    def sleep(self, seconds: float) -> None:
        self._event.wait(max(0.0, seconds))
