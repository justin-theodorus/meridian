"""Creates a strategy from its name, for the commands that run one."""

import importlib
from typing import Any

from meridian.backtest.strategy import Strategy

REFERENCE_STRATEGY = "meridian.backtest:JoinBestPrices"


def load_strategy(name: str, params: Any) -> Strategy:
    """Create the strategy named `module:Class`. Raises ValueError when that cannot be done."""
    module_name, _, class_name = name.partition(":")
    try:
        strategy_class = getattr(importlib.import_module(module_name), class_name)
        strategy = strategy_class(**params)
    except (ImportError, AttributeError, TypeError) as error:
        raise ValueError(f"Cannot create strategy {name}: {error}") from error
    if not isinstance(strategy, Strategy):
        raise ValueError(f"{name} is not a Strategy")
    return strategy
