"""Strategies for `test_sweep.py`, in a module of their own because sweep processes import them."""

import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar

from meridian.backtest import Strategy, Tick, Trading
from meridian.engine import Side

ONE = 10**8
MEETING_TIMEOUT_SECONDS = 60


@dataclass
class MeetsOtherRuns(Strategy):
    """Ends only if `runs` runs are in progress at the same time. Leaves its process ID behind."""

    name: str
    directory: str
    runs: int
    _met: ClassVar[bool] = False

    def on_tick(self, tick: Tick, trading: Trading) -> None:
        if self._met:
            return
        type(self)._met = True
        meeting = Path(self.directory)
        (meeting / self.name).write_text(str(os.getpid()))
        deadline = time.monotonic() + MEETING_TIMEOUT_SECONDS
        while len(list(meeting.iterdir())) < self.runs:
            if time.monotonic() > deadline:
                raise TimeoutError(f"{self.name} ran alone")
            time.sleep(0.01)


@dataclass
class BuysOncePerProcess(Strategy):
    """Keeps state outside its instances, which a run in a used process would find changed."""

    price: int
    _bought: ClassVar[bool] = False

    def on_tick(self, tick: Tick, trading: Trading) -> None:
        if not self._bought:
            type(self)._bought = True
            trading.submit(symbol=tick.symbol, side=Side.BUY, price=self.price * ONE, quantity=ONE)


@dataclass
class KillsItsProcess(Strategy):
    status: int

    def on_tick(self, tick: Tick, trading: Trading) -> None:
        os._exit(self.status)


@dataclass
class DividesByItsParameter(Strategy):
    divisor: int

    def on_tick(self, tick: Tick, trading: Trading) -> None:
        _ = 1 / self.divisor


class PlainStrategy(Strategy):
    """Not a dataclass, so a Backtest cannot read its parameters from it."""

    def __init__(self, size: float) -> None:
        self._size = size
