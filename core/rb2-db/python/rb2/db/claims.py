"""Conversation admission shared by embedded and server-backed databases."""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any


class ConversationClaimLost(RuntimeError):
    """A run no longer owns its conversation and must not commit."""


class ConversationClaim:
    """A run's admission token. Closing is idempotent and invalidates inherited scopes."""

    def __init__(self, release: Callable[[], None]) -> None:
        self._release = release
        self._closed = False
        self._guard = threading.Lock()

    def validate(self, txn: Any) -> None:
        if self._closed:
            raise ConversationClaimLost("conversation claim was released")

    def close(self) -> None:
        with self._guard:
            if not self._closed:
                self._closed = True
                self._release()
