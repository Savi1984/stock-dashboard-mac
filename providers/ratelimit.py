"""Per-provider rate limiting and retry with exponential back-off (NFR-3)."""
from __future__ import annotations

import logging
import random
import threading
import time
from typing import Callable, TypeVar

log = logging.getLogger(__name__)
T = TypeVar("T")


class RateLimiter:
    """Sliding-window limiter shared by every instance of a provider name."""

    _registry: dict[str, "RateLimiter"] = {}
    _registry_lock = threading.Lock()

    def __init__(self, per_minute: float | None):
        self.per_minute = float(per_minute) if per_minute else 0.0
        self._lock = threading.Lock()
        self._calls: list[float] = []

    @classmethod
    def for_provider(cls, name: str, per_minute: float | None) -> "RateLimiter":
        with cls._registry_lock:
            lim = cls._registry.get(name)
            if lim is None:
                lim = cls._registry[name] = cls(per_minute)
            else:
                lim.per_minute = float(per_minute) if per_minute else 0.0
            return lim

    def acquire(self, sleep: Callable[[float], None] = time.sleep) -> None:
        if self.per_minute <= 0:
            return
        while True:
            with self._lock:
                now = time.monotonic()
                self._calls = [t for t in self._calls if now - t < 60.0]
                if len(self._calls) < self.per_minute:
                    self._calls.append(now)
                    return
                wait = 60.0 - (now - self._calls[0]) + 0.01
            sleep(wait)


def with_retries(
    fn: Callable[[], T],
    retries: int = 2,
    base_delay: float = 1.0,
    max_delay: float = 30.0,
    no_retry: tuple[type[BaseException], ...] = (),
    sleep: Callable[[float], None] = time.sleep,
) -> T:
    attempt = 0
    while True:
        try:
            return fn()
        except no_retry:
            raise
        except Exception as exc:  # noqa: BLE001 - provider libraries raise anything
            if attempt >= retries:
                raise
            delay = min(max_delay, base_delay * (2 ** attempt)) * (0.75 + random.random() / 2)
            log.info("retrying after error", extra={"error": str(exc), "delay": round(delay, 2)})
            sleep(delay)
            attempt += 1
