# modules/grid_analyst/lib/types.py
# Copyright (c) 2026 sergson (https://github.com/sergson)
# Licensed under GNU General Public License v3.0
# DISCLAIMER: Trading cryptocurrencies involves significant risk.
# This software is for educational purposes only. Use at your own risk.
# v 0.6.0.1

"""Calculation layer contracts: candle, channel, input and recalculation result.

Data and pure channel boundary arithmetic only. No ORM, no Dash, no DB.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from . import const


@dataclass(frozen=True)
class Candle:
    """A closed (or forming) candle in raw price coordinates."""

    open_ns: int
    high: float
    low: float
    close: float


@dataclass(frozen=True)
class Channel:
    """Trading channel (tube) in normalized PNL coordinates."""

    id: Optional[int]
    state: str
    opened_at_ns: int
    closed_at_ns: Optional[int]
    upper_at_open: float
    lower_at_open: float
    width: float
    slope: float
    grid_step: float
    pos_avg: float
    drawdown: float
    liquidation: float
    normalization_generation: int
    timeframe_seconds: int
    confirm_at_ns: int = 0
    expand_until_ns: int = 0
    fixed_side: str = ''
    width_limit: float = 0.0
    breakout_at_ns: int = 0
    breakout_level: float = 0.0
    breakout_direction: str = ''
    breakout_confirm_at_ns: int = 0
    breakout_anchor_at_ns: int = 0
    breakout_anchor_level: float = 0.0

    # ---- geometry at a point in time ----
    def upper_at(self, ts_ns: int, tf_ns: int) -> float:
        if not tf_ns:
            return self.upper_at_open
        steps = (ts_ns - self.opened_at_ns) / tf_ns
        return self.upper_at_open + self.slope * steps

    def lower_at(self, ts_ns: int, tf_ns: int) -> float:
        return self.upper_at(ts_ns, tf_ns) - self.width

    def center_at(self, ts_ns: int, tf_ns: int) -> float:
        return self.upper_at(ts_ns, tf_ns) - self.width / 2.0


@dataclass(frozen=True)
class RecalcInput:
    """Everything a pure recalculation needs. Assembled from the DB in models.py."""

    now_ns: int
    candles: list[Candle]
    channel: Optional[Channel]          # active channel (None — bootstrap needed)
    p_ref: Optional[float]              # normalization reference price
    leverage: float
    strategy: str
    max_count: int
    breakeven_pnl: float
    generation: int
    tf_seconds: int
    chain: list[Channel] = field(default_factory=list)  # channel history
    breakout_share: float = const.DEFAULT_BREAKOUT_SHARE
    min_series: int = const.DEFAULT_MIN_SERIES
    center_shift: int = const.DEFAULT_CENTER_SHIFT
    last_out_ts: int = 0                # guards against repeated triggering
    stale_candles: int = const.DEFAULT_STALE_CANDLES
    confirm_candles: int = 0            # 0 -> min_series + center_shift + 1
    pending_until_ns: int = 0           # active breakout confirmation window
    breakout_anchor: Optional[dict] = None  # live-c0: {ts_ns, level, direction, ...}
    channel_type: str = const.DEFAULT_CHANNEL_TYPE
    edge_dead_zone: float = const.DEFAULT_EDGE_DEAD_ZONE
    long_zone_upper: float = const.DEFAULT_LONG_ZONE_UPPER
    short_zone_lower: float = const.DEFAULT_SHORT_ZONE_LOWER
    beta_tf: float = const.DEFAULT_BETA_TF


@dataclass(frozen=True)
class RecalcResult:
    """Recalculation result: what to write and what to expose."""

    action: str
    status: str
    reason: Optional[str]
    channel: Optional[Channel]          # channel to write as active
    deactivate_channel_id: Optional[int]
    p_ref: float
    generation: int
    parameters: dict                    # {'long': {...}, 'short': {...}}
    diagnostics: dict = field(default_factory=dict)
    last_out_ts: int = 0
    closed_at_ns: Optional[int] = None
    close_channel_id: Optional[int] = None
    close_channel_at_ns: Optional[int] = None
    pending_until_ns: int = 0           # NEW: confirmation window
    breakout: Optional[dict] = None       # pending/confirmed B to persist
    cancel_breakout: bool = False         # clear the active B point
    drop_building_id: Optional[int] = None

    @property
    def accepted(self) -> bool:
        return self.action in (
            const.ACTION_BOOTSTRAP,
            const.ACTION_NEW_CHANNEL,
            const.ACTION_REBUILD,
        )
