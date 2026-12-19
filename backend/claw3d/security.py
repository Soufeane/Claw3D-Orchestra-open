"""Small bounded security primitives for the local Claw3D server."""
from __future__ import annotations

import time
from collections import OrderedDict, deque
from threading import Lock
from typing import Callable


class LoginRateLimiter:
    """Sliding-window login limiter with bounded client state.

    Each admitted login request consumes one attempt. Successful authentication
    clears that client's history. Unknown clients fail closed when the bounded
    registry is full; expired entries are pruned before each operation.
    """

    def __init__(
        self,
        max_attempts: int = 5,
        window_seconds: int = 60,
        max_clients: int = 4096,
        clock: Callable[[], float] = time.monotonic,
    ):
        if max_attempts < 1 or window_seconds < 1 or max_clients < 1:
            raise ValueError("rate limiter limits must be positive")
        self.max_attempts = max_attempts
        self.window_seconds = window_seconds
        self.max_clients = max_clients
        self._clock = clock
        self._attempts: OrderedDict[str, deque[float]] = OrderedDict()
        self._lock = Lock()

    def _prune(self, now: float) -> None:
        expired = []
        for key, attempts in self._attempts.items():
            while attempts and now - attempts[0] >= self.window_seconds:
                attempts.popleft()
            if not attempts:
                expired.append(key)
        for key in expired:
            del self._attempts[key]

    def consume(self, key: str) -> bool:
        """Atomically allow and record one attempt, or reject it."""
        now = self._clock()
        with self._lock:
            self._prune(now)
            attempts = self._attempts.get(key)
            if attempts is None:
                if len(self._attempts) >= self.max_clients:
                    return False
                attempts = deque()
                self._attempts[key] = attempts
            if len(attempts) >= self.max_attempts:
                self._attempts.move_to_end(key)
                return False
            attempts.append(now)
            self._attempts.move_to_end(key)
            return True

    def reset(self, key: str) -> None:
        """Clear the attempt history after successful authentication."""
        with self._lock:
            self._attempts.pop(key, None)

    def tracked_clients(self) -> int:
        """Return current registry size for diagnostics and boundedness tests."""
        with self._lock:
            self._prune(self._clock())
            return len(self._attempts)


def purge_expired_sessions(db, now_iso: str) -> int:
    """Delete expired sessions within the caller's active transaction."""
    cursor = db.execute(
        "DELETE FROM sessions WHERE expires_at <= ?",
        (now_iso,),
    )
    return cursor.rowcount
