"""Display formatting shared by the result views.

One place so the two surfaces that show a match rate cannot drift apart.
"""

import math
from typing import Union


def _truncate2(value: float) -> float:
    """Truncate toward zero to two decimals (no banker's rounding)."""
    if value == 0:
        return 0.0
    return math.trunc(value * 100) / 100.0


def format_percent(value: Union[int, float, None], suffix: bool = True) -> str:
    """Format a 0-100 rate with two decimals.

    Two decimals is the compromise: a whole number turns 99.6% into 100%,
    which reads as "no differences", while four is noise. The value is
    clamped, then truncated — never rounded to a whole percent, so a real
    figure like 99.999% stays 99.99% instead of showing a false 100.00%.
    """
    try:
        number = float(value or 0)
    except (TypeError, ValueError):
        number = 0.0
    number = max(0.0, min(100.0, number))
    number = _truncate2(number)
    return f"{number:.2f}%" if suffix else f"{number:.2f}"
