import random


class Backoff:
    """Delays that double from `initial` up to `maximum` seconds, each cut by up to half at random.

    The random part keeps clients that failed together from retrying together.
    """

    def __init__(self, initial: float, maximum: float) -> None:
        self._initial = initial
        self._maximum = maximum
        self._current = initial

    def next_delay(self) -> float:
        delay = self._current * random.uniform(0.5, 1)
        self._current = min(self._current * 2, self._maximum)
        return delay

    def reset(self) -> None:
        self._current = self._initial
