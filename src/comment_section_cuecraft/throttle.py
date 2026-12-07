"""单线程随机节流：两次采集动作之间随机停顿，可被停止请求打断。"""

from __future__ import annotations

import random
import time
from collections.abc import Callable

from . import runner


class Throttle:
    def __init__(
        self,
        min_seconds: float,
        max_seconds: float,
        sleep: Callable[[float], None] = runner.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if min_seconds < 0 or max_seconds < min_seconds:
            raise ValueError("间隔设置不对：需要 0 <= 最小值 <= 最大值")
        self.min_seconds = min_seconds
        self.max_seconds = max_seconds
        self._sleep = sleep
        self._clock = clock
        self._last: float | None = None

    def wait(self) -> float:
        waited = 0.0
        if self._last is not None:
            target = random.uniform(self.min_seconds, self.max_seconds)
            remaining = target - (self._clock() - self._last)
            if remaining > 0:
                self._sleep(remaining)
                waited = remaining
        self._last = self._clock()
        return waited

    def mark(self) -> None:
        self._last = self._clock()

    def pick(self) -> float:
        return random.uniform(self.min_seconds, self.max_seconds)
