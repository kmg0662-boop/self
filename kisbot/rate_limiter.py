"""API 초당 호출 제한을 넘지 않도록 호출 사이에 최소 간격을 강제한다."""
from __future__ import annotations

import threading
import time


class RateLimiter:
    """모든 REST 호출이 같은 인스턴스의 wait()를 거치면, 호출 간격이 min_interval 이상으로 보장된다.

    여러 스레드에서 동시에 불러도 안전하다(락으로 순서를 세운다).
    """

    def __init__(self, min_interval: float, clock=time.monotonic, sleep=time.sleep):
        self.min_interval = min_interval
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._next_allowed = 0.0

    def wait(self) -> None:
        with self._lock:
            now = self._clock()
            if now < self._next_allowed:
                self._sleep(self._next_allowed - now)
                now = self._next_allowed
            self._next_allowed = now + self.min_interval
