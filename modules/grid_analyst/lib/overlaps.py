# modules/grid_analyst/lib/overlaps.py
# Copyright (c) 2026 sergson (https://github.com/sergson)
# Licensed under GNU General Public License v3.0
# DISCLAIMER: Trading cryptocurrencies involves significant risk.
# This software is for educational purposes only. Use at your own risk.
# v 0.6.0.1

"""Shadow overlap statistics (§3.2 of plan v11, revision).

Shadows are measured in a single coordinate system (common `p_ref`). Candle
centrality is estimated from the shadow midpoint `(H + L) / 2` — thus the candle
position does not depend on where the price closed inside the range.

For each pair of closed candles a positive overlap is computed

    D = min(H_b, H_i) - max(L_b, L_i),   D > 0

and classified by relative position:

* `up`   — `I` enters `B` from above  (`L_b < L_i < H_b < H_i`);
* `down` — `I` enters `B` from below  (`L_i < L_b < H_i < H_b`);
* `both` — one shadow is nested inside the other (including an exact match).

Nesting is counted on both sides: an overlap has no dedicated
direction, so its contribution goes to both `up` and `down`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Optional

from . import const, pnl
from .types import Candle


@dataclass(frozen=True)
class Overlaps:
    """Overlap statistics result.

    `upper` and `lower` — mean overlaps in the up/down directions
    (compatible with `channels.py`). The other fields are diagnostics.
    """

    upper: float
    lower: float
    pairs: int
    central_candles: int
    low_sample: bool

    upper_cv: float = 0.0
    upper_min: float = 0.0
    upper_max: float = 0.0
    lower_cv: float = 0.0
    lower_min: float = 0.0
    lower_max: float = 0.0
    both_mean: float = 0.0
    both_count: int = 0
    up_count: int = 0
    down_count: int = 0
    overlaps_count: int = 0


EMPTY = Overlaps(
    upper=0.0, lower=0.0, pairs=0, central_candles=0, low_sample=True,
)


def _stats(values: list[float]) -> tuple[float, float, float, float, int]:
    """Mean, coefficient of variation, min, max, count."""
    n = len(values)
    if not n:
        return 0.0, 0.0, 0.0, 0.0, 0
    mean = sum(values) / n
    if n > 1:
        std = (sum((v - mean) ** 2 for v in values) / n) ** 0.5
    else:
        std = 0.0
    cv = std / mean if mean > 0.0 else 0.0
    return mean, cv, min(values), max(values), n


def compute_overlaps(
    candles: list[Candle],
    p_ref: float,
    leverage: float,
    bounds_at: Callable[[int], Optional[tuple[float, float]]],
    edge_dead_zone: float = const.CENTRALITY_MIN,
    centrality_min: float = const.CENTRALITY_MIN,
    window: int = const.STATS_WINDOW,
    min_pairs: int = const.MIN_PAIRS,
) -> Overlaps:
    """Full-shadow overlap statistics.

    `bounds_at(ts_ns) -> (lower_pnl, width) | None` — parameters of the channel
    active at `ts_ns`. Used to drop candles without an active channel
    (`width <= 0`) and to filter candles at channel edges by the
    centrality of the shadow midpoint `(H + L) / 2`.

    `centrality_flor` comes from `const.CENTRALITY_MIN` and edge_dead_zone; pass `0.0`
    to disable the filter (e.g. for diagnostic purposes).
    """

    centrality_floor = max(centrality_min, edge_dead_zone)
    if not candles or not p_ref:
        return EMPTY

    tail = list(candles)[-window:]
    prepared: list[tuple[float, float]] = []

    for candle in tail:
        bounds = bounds_at(candle.open_ns)
        if not bounds:
            continue
        lower_pnl, width = bounds
        if width <= 0.0:
            continue

        low_p = pnl.pnl_price(candle.low, p_ref, leverage)
        high_p = pnl.pnl_price(candle.high, p_ref, leverage)
        if low_p > high_p:
            low_p, high_p = high_p, low_p

        if centrality_floor > 0.0:
            mid_p = (low_p + high_p) / 2.0
            position = pnl.price_position(mid_p, lower_pnl, width)
            if pnl.centrality(position) < centrality_floor:
                continue

        prepared.append((low_p, high_p))

    n = len(prepared)
    if n < 2:
        return Overlaps(
            upper=0.0, lower=0.0, pairs=0, central_candles=n,
            low_sample=True,
        )

    up: list[float] = []
    down: list[float] = []
    both: list[float] = []

    for i in range(n):
        L_b, H_b = prepared[i]
        for j in range(i + 1, n):
            L_i, H_i = prepared[j]
            D = min(H_b, H_i) - max(L_b, L_i)
            if D <= 0.0:
                continue

            if (L_b <= L_i and H_i <= H_b) or (L_i <= L_b and H_b <= H_i):
                # One interval is nested in the other (including an exact match).
                both.append(D)
                up.append(D)
                down.append(D)
            elif L_b < L_i:
                # After excluding nesting this is equivalent to
                # L_b < L_i < H_b < H_i.
                up.append(D)
            else:
                # L_i < L_b, equivalent to L_i < L_b < H_i < H_b.
                down.append(D)

    up_mean, up_cv, up_lo, up_hi, up_n = _stats(up)
    dn_mean, dn_cv, dn_lo, dn_hi, dn_n = _stats(down)
    bt_mean, _, _, _, bt_n = _stats(both)

    return Overlaps(
        upper=up_mean,
        lower=dn_mean,
        pairs=n * (n - 1) // 2,
        central_candles=n,
        low_sample=(up_n < min_pairs) or (dn_n < min_pairs),
        upper_cv=up_cv,
        upper_min=up_lo,
        upper_max=up_hi,
        lower_cv=dn_cv,
        lower_min=dn_lo,
        lower_max=dn_hi,
        both_mean=bt_mean,
        both_count=bt_n,
        up_count=up_n,
        down_count=dn_n,
        overlaps_count=up_n + dn_n - bt_n,
    )