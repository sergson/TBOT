# modules/grid_analyst/lib/pnl.py
# Copyright (c) 2026 sergson (https://github.com/sergson)
# Licensed under GNU General Public License v3.0
# DISCLAIMER: Trading cryptocurrencies involves significant risk.
# This software is for educational purposes only. Use at your own risk.
# v 0.6.0

"""Normalization, centrality, side targets, strategy drawdown, affinity.

Pure layer: no ORM, Dash, DB or process time (time is passed as an argument).

Mapping to plan v11: §3.1 (normalization and renormalization), §3.3
(centrality), §3.6 (side target and admissibility), §3.7 (D and Q).
"""

from __future__ import annotations

from . import const


# ----------------------------------------------------------------------
# §3.1 Normalization
# ----------------------------------------------------------------------
def pnl_price(price: float, p_ref: float, leverage: float) -> float:
    """PNL % at `leverage` relative to the reference price `p_ref`."""
    if not p_ref:
        return 0.0
    return (price - p_ref) / p_ref * leverage * 100.0


def renorm_scale(p_ref_old: float, p_ref_new: float) -> float:
    """Renormalization scale `r = p_ref_old / p_ref_new`."""
    if not p_ref_old or not p_ref_new:
        raise ValueError("renorm_scale: p_ref must be non-zero")
    return p_ref_old / p_ref_new


def renorm_shift(scale: float, leverage: float) -> float:
    """Vertical picture shift `shift = L · 100 · (r − 1)`."""
    return leverage * 100.0 * (scale - 1.0)


def affine(value: float, scale: float, shift: float = 0.0) -> float:
    """Affine difference transform: `value · r` (shift applies to bounds only)."""
    return value * scale + shift


# ----------------------------------------------------------------------
# §3.3 Centrality and price position
# ----------------------------------------------------------------------
def clamp01(value: float) -> float:
    if value < 0.0:
        return 0.0
    if value > 1.0:
        return 1.0
    return value


def centrality(p: float) -> float:
    """`1` at the channel center, `0` at the bounds."""
    return 1.0 - (2.0 * abs(p - 0.5)) ** 2


def price_position(p_pnl: float, lower: float, width: float) -> float:
    """Price position within the channel, clipped to [0, 1]."""
    if width <= 0.0:
        return 0.0
    return clamp01((p_pnl - lower) / width)


def side_in_zone(side: str, p: float, edge_dead_zone: float,
                 long_zone_upper: float, short_zone_lower: float) -> bool:
    """Price position is inside the side's trading zone.

    Dead zone has priority and forbids both sides.  The zone boundary
    belongs to long, which keeps the long/short split unambiguous.
    """
    p = clamp01(p)
    if p < edge_dead_zone or p > 1.0 - edge_dead_zone:
        return False
    if side == 'long':
        return p <= long_zone_upper
    if side == 'short':
        return p > short_zone_lower
    return False


# ----------------------------------------------------------------------
# §3.7 Strategy drawdown and liquidation level
# ----------------------------------------------------------------------
def level_weights(count: int, strategy: str) -> list[float]:
    """Relative level volumes `w_i` (0 — entry, 1..count — averaging)."""
    n = max(int(count), 0)
    if strategy == 'equal':
        return [1.0] * (n + 1)
    if strategy == 'sum_prev':
        return [1.0] + [2.0 ** (i - 1) for i in range(1, n + 1)]
    if strategy == 'double':
        return [2.0 ** (i + 1) for i in range(n + 1)]
    if strategy == 'triple':
        return [1.0] + [3.0 ** (i - 1) for i in range(1, n + 1)]
    return [1.0] * (n + 1)


def strategy_pos_avg(grid_step: float, count: int, strategy: str) -> float:
    """Average entry price in PNL space (formerly strategy_drawdown)."""
    n = max(int(count), 0)
    if n <= 0:
        return 0.0
    a = float(grid_step)
    if strategy == 'equal':
        return a * n / 2.0
    if strategy == 'sum_prev':
        return a * ((n - 1) * 2.0 ** n + 1.0) / 2.0 ** n
    if strategy == 'double':
        return a * ((n - 1) * 2.0 ** (n + 2) + 4.0) / (2.0 ** (n + 2) - 2.0)
    if strategy == 'triple':
        return a * (3.0 ** n * (2 * n - 1) + 1.0) / (2.0 * (3.0 ** n + 1.0))
    return a * n / 2.0


def strategy_drawdown(grid_step: float, count: int,
                      pos_avg: float) -> float:
    """True drawdown: distance from the average to the last grid level."""
    n = max(int(count), 0)
    return max(float(grid_step) * n - float(pos_avg), 0.0)

def liquidation_level(width: float, drawdown: float) -> float:
    """`Q = W - D`."""
    return width - drawdown


# ----------------------------------------------------------------------
# §3.6 Side targets and the validity invariant
# ----------------------------------------------------------------------
def side_targets(o_up: float, o_down: float, beta: float, drawdown: float,
                 c: float) -> tuple[float, float]:
    """`T_long = O_down·c + β − D`, `T_short = O_up·c − β − D`."""
    return (o_down * c + beta - drawdown,
            o_up * c - beta - drawdown)


def raw_targets(o_up: float, o_down: float, beta: float,
                drawdown: float) -> tuple[float, float]:
    """`T^raw_side = T_side(c=1) at p=0.5` — validity invariant (not exposed)."""
    return side_targets(o_up, o_down, beta, drawdown, 1.0)


def channel_valid(raw_long: float, raw_short: float, breakeven: float) -> bool:
    """A channel is valid while at least one side yields PNL above the threshold."""
    return max(raw_long, raw_short) > breakeven


def side_allowed(target: float, breakeven: float, c: float) -> bool:
    """Side admissibility: target not below the threshold and price not at the channel edge."""
    return target >= breakeven and c >= const.CENTRALITY_MIN


# ----------------------------------------------------------------------
# Helper: mean pnl and position drawdown by actual weights (for tests and diagnostics)
# ----------------------------------------------------------------------
def pos_avg_from_weights(grid_step: float, weights: list[float]) -> float:
    total = sum(weights)
    if total <= 0.0:
        return 0.0
    weighted = sum(i * w for i, w in enumerate(weights))
    return float(grid_step) * weighted / total

def drawdown_from_weights(grid_step, weights):
    total = sum(weights)
    if total <= 0.0:
        return 0.0
    pos_avg = grid_step * sum(i * w for i, w in enumerate(weights)) / total
    return max(grid_step * (len(weights) - 1) - pos_avg, 0.0)
