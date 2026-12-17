# modules/grid_analyst/lib/channels.py
# Copyright (c) 2026 sergson (https://github.com/sergson)
# Licensed under GNU General Public License v3.0
# DISCLAIMER: Trading cryptocurrencies involves significant risk.
# This software is for educational purposes only. Use at your own risk.

"""Pure state machine for the trading channel chain (§3.4-3.9, §3.12 of plan v11).

Input — `RecalcInput` (candles, active channel, chain, parameters), output —
`RecalcResult` (what to write and what to return to grid). No ORM, no Dash, no DB,
no process time: the current time comes in `now_ns`.

Key invariants:
* the first channel is horizontal (`β = 0`), width — the window range;
* a new channel appears only on a breakout or on loss of validity;
* check order: breakout → (if no breakout) validity → rebuild;
* each candle's centrality is computed against the channel active at its moment;
* the calculation terminates in a finite number of steps in one of the states;
* an invalid channel does not become active, the old one stays `active`.
"""

from __future__ import annotations

import math
from dataclasses import replace
from typing import Callable, Optional

from . import const, overlaps, pnl
from .types import Candle, Channel, RecalcInput, RecalcResult

EPS = 1e-9


# ----------------------------------------------------------------------
# Common helpers
# ----------------------------------------------------------------------
def closed_candles(candles: list[Candle], now_ns: int,
                   tf_seconds: int) -> list[Candle]:
    """Closed candles only, ASC.

    An unclosed candle is dropped by the rule "open time + TF duration ≤
    current time", not "the first in the list".
    """
    tf_ns = tf_seconds * 1_000_000_000
    result = [c for c in candles if c.open_ns + tf_ns <= now_ns]
    result.sort(key=lambda c: c.open_ns)
    return result


def ceil_width(width: float) -> float:
    """Round width up to 0.01 PNL (`W_new` per §3.8)."""
    return math.ceil(round(width, 6) * 100.0) / 100.0


def make_channel(opened_at_ns: int, upper_at_open: float, width: float,
                 slope: float, inp: RecalcInput) -> Channel:
    """Build a channel and derive `A`, `D`, `Q` from its width (§3.7)."""
    count = max(int(inp.max_count), 1)
    grid_step = width / (count + 1)
    pos_avg = pnl.strategy_pos_avg(grid_step, count, inp.strategy)
    drawdown = pnl.strategy_drawdown(grid_step, count, pos_avg)
    liquidation = pnl.liquidation_level(width, drawdown)
    return Channel(
        id=None,
        state=const.STATE_ACTIVE,
        opened_at_ns=opened_at_ns,
        closed_at_ns=None,
        upper_at_open=upper_at_open,
        lower_at_open=upper_at_open - width,
        width=width,
        slope=slope,
        grid_step=grid_step,
        pos_avg=pos_avg,
        drawdown=drawdown,
        liquidation=liquidation,
        normalization_generation=inp.generation,
        timeframe_seconds=inp.tf_seconds,
    )


def geometry_ok(channel: Channel) -> bool:
    """`A > 0`, `D ≥ 0`, `Q > 0` — otherwise there is nothing to trade."""
    return (channel.width > 0.0
            and channel.grid_step > 0.0
            and channel.drawdown >= 0.0
            and channel.liquidation > 0.0)


def position_of(candle: Candle, channel: Channel, p_ref: float,
                leverage: float, tf_ns: int) -> tuple[float, float, float]:
    """`(p, centrality, close_pnl)` for a candle in the given channel."""
    close_p = pnl.pnl_price(candle.close, p_ref, leverage)
    lower_p = channel.lower_at(candle.open_ns, tf_ns)
    p = pnl.price_position(close_p, lower_p, channel.width)
    return p, pnl.centrality(p), close_p


def renormalize_channel(channel: Channel, scale: float,
                        shift: float) -> Channel:
    """Affine channel transform (§3.1): differences by `r`, bounds by `shift`."""
    return replace(
        channel,
        upper_at_open=pnl.affine(channel.upper_at_open, scale, shift),
        lower_at_open=pnl.affine(channel.lower_at_open, scale, shift),
        width=pnl.affine(channel.width, scale),
        slope=pnl.affine(channel.slope, scale),
        grid_step=pnl.affine(channel.grid_step, scale),
        pos_avg=pnl.affine(channel.pos_avg, scale),
        drawdown=pnl.affine(channel.drawdown, scale),
        liquidation=pnl.affine(channel.liquidation, scale),
    )


# ----------------------------------------------------------------------
# Resolving "the channel active at time t"
# ----------------------------------------------------------------------
def chain_resolver(chain: list[Channel], extra: Optional[Channel],
                   tf_ns: int) -> Callable[[int], Optional[tuple[float, float]]]:
    """Function `ts -> (lower_pnl, width)` over the channel history.

    A `building` row is only a visual candidate; it does not participate in
    active channel resolution. `extra` is appended to the end of the chain
    and displaces the channel with the same `id` from its opening moment.
    """
    ordered = [c for c in chain
               if c is not None and c.state != const.STATE_BUILDING]
    if extra is not None:
        if extra.id is not None:
            ordered = [c for c in ordered if c.id != extra.id]
        ordered.append(extra)
    ordered.sort(key=lambda c: c.opened_at_ns)

    def resolver(ts_ns: int) -> Optional[tuple[float, float]]:
        found: Optional[Channel] = None
        for channel in ordered:
            if channel.opened_at_ns > ts_ns:
                break
            closed_at = channel.closed_at_ns
            if closed_at is None or ts_ns < closed_at:
                found = channel
        if found is None:
            return None
        return found.lower_at(ts_ns, tf_ns), found.width

    return resolver



def _overlaps(inp: RecalcInput, channel: Optional[Channel],
              closed: list[Candle], p_ref: float,
              tf_ns: int) -> overlaps.Overlaps:
    resolver = chain_resolver(inp.chain, channel, tf_ns)
    return overlaps.compute_overlaps(
        closed, p_ref, inp.leverage, resolver)


# ----------------------------------------------------------------------
# Parameter output
# ----------------------------------------------------------------------
def build_parameters(inp: RecalcInput, channel: Channel, o_up: float,
                     o_down: float, p: float, c: float,
                     low_sample: bool) -> tuple[dict, dict]:
    """Side sets in contract terms + diagnostics for the card."""
    t_long, t_short = pnl.side_targets(
        o_up, o_down, channel.slope, channel.drawdown, c)
    raw_long, raw_short = pnl.raw_targets(
        o_up, o_down, channel.slope, channel.drawdown)
    geo = geometry_ok(channel)
    # NEW: a geometrically impossible channel cannot be "valid",
    # otherwise B6 would report ok with A <= 0 / Q <= 0
    is_channel_valid = pnl.channel_valid(
        raw_long, raw_short, inp.breakeven_pnl) and geo

    parameters: dict = {}
    for side, target in (('long', t_long), ('short', t_short)):
        reasons = []
        if not geo:
            reasons.append(const.STATUS_GEOMETRY_IMPOSSIBLE)
        if c < const.CENTRALITY_MIN:
            reasons.append('price_at_channel_edge')
        if target < inp.breakeven_pnl:
            reasons.append('target_below_breakeven')
        parameters[side] = {
            'allowed': not reasons,
            'deny_reason': ','.join(reasons) if reasons else None,
            'leverage': float(inp.leverage),
            'averaging_strategy': inp.strategy,
            'averaging_threshold_pnl': channel.grid_step,
            'max_averaging_count': int(inp.max_count),
            'close_pnl': target,
            'liquidation_pnl': channel.liquidation,
            'breakeven_pnl': float(inp.breakeven_pnl),
            'channel_valid': is_channel_valid,           # NEW
            # card and DB; not part of the grid contract
            'side_target': target,
            'price_position': p,
            'centrality': c,
            'upper_overlap': o_up,
            'lower_overlap': o_down,
            'grid_step': channel.grid_step,
            'pos_avg': channel.pos_avg,
            'strategy_drawdown': channel.drawdown,
            'liquidation_level': channel.liquidation,
            'channel_width': channel.width,
            'channel_slope': channel.slope,
            'raw_target_long': raw_long,
            'raw_target_short': raw_short,
            'low_sample': low_sample,
        }

    diagnostics = {
        'upper_overlap': o_up,
        'lower_overlap': o_down,
        'price_position': p,
        'centrality': c,
        'target_long': t_long,
        'target_short': t_short,
        'raw_target_long': raw_long,
        'raw_target_short': raw_short,
        'channel_valid': is_channel_valid,
        'geometry_ok': geo,
        'channel_width': channel.width,
        'grid_step': channel.grid_step,
        'pos_avg': channel.pos_avg,
        'strategy_drawdown': channel.drawdown,
        'liquidation_level': channel.liquidation,
        'channel_slope': channel.slope,
        'low_sample': low_sample,
    }
    return parameters, diagnostics



def status_for(parameters: dict, channel_valid: bool = True) -> str:
    allowed = [parameters[s]['allowed'] for s in ('long', 'short')]
    if all(allowed):
        return const.STATUS_OK
    if any(allowed):
        return const.STATUS_OK_PARTIAL
    if not channel_valid:
        return const.STATUS_CHANNEL_INVALID
    return const.STATUS_OK



def denied_parameters(reason: str) -> dict:
    return {
        'long': {'allowed': False, 'deny_reason': reason,
                 'channel_valid': False},
        'short': {'allowed': False, 'deny_reason': reason,
                  'channel_valid': False},
    }



def _result(inp: RecalcInput, action: str, status: str,
            reason: Optional[str] = None,
            channel: Optional[Channel] = None,
            deactivate: Optional[int] = None,
            parameters: Optional[dict] = None,
            diagnostics: Optional[dict] = None,
            last_out_ts: Optional[int] = None,
            closed_at_ns: Optional[int] = None,
            p_ref: Optional[float] = None,
            pending_until_ns: int = 0) -> RecalcResult:
    return RecalcResult(
        action=action,
        status=status,
        reason=reason,
        channel=channel,
        deactivate_channel_id=deactivate,
        p_ref=float(p_ref if p_ref is not None else (inp.p_ref or 0.0)),
        generation=inp.generation,
        parameters=parameters or denied_parameters(reason or status),
        diagnostics=diagnostics or {},
        last_out_ts=(inp.last_out_ts if last_out_ts is None else last_out_ts),
        closed_at_ns=closed_at_ns,
        pending_until_ns=pending_until_ns,
    )



# ----------------------------------------------------------------------
# State of a specific channel
# ----------------------------------------------------------------------
def refresh_geometry(channel: Channel, strategy: str,
                     max_count: int) -> Channel:
    """Recalculate A, pos_avg, D, Q from the current strategy and max_count.

    Independent of RecalcInput: called both from the machine (state_for,
    accept_channel) and from models.py to sync the DB after a
    strategy / max_count.
    """
    count = max(int(max_count), 1)
    grid_step = channel.width / (count + 1)
    pos_avg = pnl.strategy_pos_avg(grid_step, count, strategy)
    drawdown = pnl.strategy_drawdown(grid_step, count, pos_avg)
    liquidation = pnl.liquidation_level(channel.width, drawdown)
    return replace(channel, grid_step=grid_step, pos_avg=pos_avg,
                   drawdown=drawdown, liquidation=liquidation)


def _refresh_geometry(channel: Channel, inp: RecalcInput) -> Channel:
    """Internal shortcut for the state machine."""
    return refresh_geometry(channel, inp.strategy, inp.max_count)

def _is_stale(channel: Channel, closed: list[Candle], p_ref: float,
              leverage: float, tf_ns: int,
              k: int = const.DEFAULT_STALE_CANDLES) -> bool:
    """All last `k` candles entirely outside `[lower, upper]`.

    A young channel (opened less than `k` candles ago) is not considered dead.
    `k <= 0` disables the check.
    """
    k = int(k or 0)
    if k <= 0 or len(closed) < k:
        return False
    if channel.width <= 0.0:
        return True
    if channel.opened_at_ns > closed[-k].open_ns:
        return False
    for candle in closed[-k:]:
        upper = channel.upper_at(candle.open_ns, tf_ns)
        lower = upper - channel.width
        low_p = pnl.pnl_price(candle.low, p_ref, leverage)
        high_p = pnl.pnl_price(candle.high, p_ref, leverage)
        if not (high_p < lower or low_p > upper):
            return False
    return True


def state_for(inp: RecalcInput, channel: Channel, closed: list[Candle],
              p_ref: float, tf_ns: int,
              live: Optional[Candle] = None) -> dict:
    """State: validity, overlaps and parameters for a side.

    `p`/`centrality` are computed from live.close if live is given;
    geometry — at live.open_ns (the same formula as for a closed candle).
    Statistics/overlaps stay based on closed.
    """
    channel = _refresh_geometry(channel, inp)
    stats = _overlaps(inp, channel, closed, p_ref, tf_ns)
    p, c, _close_p = position_of(
        live or closed[-1], channel, p_ref, inp.leverage, tf_ns)
    parameters, diagnostics = build_parameters(
        inp, channel, stats.upper, stats.lower, p, c, stats.low_sample)
    diagnostics.update({
        'pairs': stats.pairs,
        'central_candles': stats.central_candles,
    })
    return {
        'stats': stats,
        'p': p,
        'c': c,
        'parameters': parameters,
        'diagnostics': diagnostics,
        'valid': bool(diagnostics['channel_valid']),
        'status': status_for(parameters, bool(diagnostics['channel_valid'])),
    }



# ----------------------------------------------------------------------
# Bootstrap of the first channel (§3.4)
# ----------------------------------------------------------------------
def _bootstrap(inp: RecalcInput, closed: list[Candle],
               tf_ns: int) -> RecalcResult:
    window = closed[-const.W_PROV_STEPS:]
    need = max(int(inp.min_series), 3)
    if len(window) < need:
        return _result(
            inp, const.ACTION_NONE, const.STATUS_INSUFFICIENT_DATA,
            f'at least {need} closed candles are required, got {len(window)}')

    p_ref = float(inp.p_ref or 0.0) or window[-1].close
    if p_ref <= 0.0:
        return _result(inp, const.ACTION_NONE, const.STATUS_INSUFFICIENT_DATA,
                       'invalid normalization reference price')

    # 1) sloped channel by regression (the same code as for rebuild)
    channel = build_from_regression(inp, closed, p_ref)
    source = 'regression'

    # 2) fallback — horizontal channel over the window range
    if channel is None or not geometry_ok(channel):
        highs = [pnl.pnl_price(c.high, p_ref, inp.leverage) for c in window]
        lows  = [pnl.pnl_price(c.low,  p_ref, inp.leverage) for c in window]
        upper = max(highs)
        width = ceil_width(max(upper - min(lows), EPS))
        channel = make_channel(window[0].open_ns, upper, width, 0.0, inp)
        source = 'range'

    if not geometry_ok(channel):
        return _result(
            inp, const.ACTION_NONE, const.STATUS_GEOMETRY_IMPOSSIBLE,
            'neither regression nor window range yields working geometry',
            p_ref=p_ref)

    stats = _overlaps(inp, channel, window, p_ref, tf_ns)
    p, c, _ = position_of(window[-1], channel, p_ref, inp.leverage, tf_ns)
    parameters, diagnostics = build_parameters(
        inp, channel, stats.upper, stats.lower, p, c, stats.low_sample)
    diagnostics.update({
        'pairs': stats.pairs,
        'central_candles': stats.central_candles,
        'bootstrap_candles': len(window),
        'bootstrap_source': source,                    # NEW: for diagnostics
    })

    if not diagnostics['channel_valid']:
        return _result(
            inp, const.ACTION_NONE, const.STATUS_CHANNEL_INVALID,
            f'bootstrap ({source}): neither side reaches '
            f'the breakeven threshold',
            channel=replace(channel, state=const.STATE_BUILDING),
            parameters=parameters,
            diagnostics=diagnostics, p_ref=p_ref)

    return _result(
        inp, const.ACTION_BOOTSTRAP, status_for(parameters, bool(diagnostics['channel_valid'])), None,
        channel=channel, parameters=parameters, diagnostics=diagnostics,
        p_ref=p_ref)


# ----------------------------------------------------------------------
# Rebuild on loss of validity (§3.9, formula F9)
# ----------------------------------------------------------------------
def _linear_slope(xs: list[float], ys: list[float]) -> float:
    n = len(xs)
    if n < 2:
        return 0.0
    mean_x = sum(xs) / n
    mean_y = sum(ys) / n
    denominator = sum((x - mean_x) ** 2 for x in xs)
    if denominator <= 0.0:
        return 0.0
    return sum((x - mean_x) * (y - mean_y)
               for x, y in zip(xs, ys)) / denominator


def build_from_regression(inp: RecalcInput, closed: list[Candle],
                          p_ref: float,
                          opened_at_ns: Optional[int] = None
                          ) -> Optional[Channel]:
    """Sloped channel over the window: β — regression over shadow midpoints (F9).

    `opened_at_ns` — channel opening moment; line and width are computed over
    the whole `W_PROV_STEPS` window, but `upper_at_open` is recalculated at that
    moment. `None` — opening at the first candle of the window (bootstrap).
    """
    window = closed[-const.W_PROV_STEPS:]
    if len(window) < 3:
        return None
    xs = [float(i) for i in range(len(window))]
    mids = [(pnl.pnl_price(c.low, p_ref, inp.leverage)
             + pnl.pnl_price(c.high, p_ref, inp.leverage)) / 2.0
            for c in window]
    slope = _linear_slope(xs, mids)
    detrended_high = [pnl.pnl_price(c.high, p_ref, inp.leverage) - slope * x
                      for c, x in zip(window, xs)]
    detrended_low = [pnl.pnl_price(c.low, p_ref, inp.leverage) - slope * x
                     for c, x in zip(window, xs)]
    upper = max(detrended_high)
    width = ceil_width(max(upper - min(detrended_low), EPS))

    base_ns = window[0].open_ns
    tf_ns = int(inp.tf_seconds or 0) * 1_000_000_000
    steps = 0
    if opened_at_ns is not None and tf_ns > 0:
        steps = int(round((int(opened_at_ns) - base_ns) / tf_ns))
        steps = max(0, min(steps, len(window) - 1))
    anchor_ns = base_ns + steps * tf_ns
    upper_at_open = upper + slope * steps
    return make_channel(anchor_ns, upper_at_open, width, slope, inp)



# ----------------------------------------------------------------------
# Deriving a new tube from a breakout (§3.8)
# ----------------------------------------------------------------------
def detect_breakout(inp: RecalcInput, closed: list[Candle], p_ref: float,
                    tf_ns: int, channel: Optional[Channel] = None) -> Optional[dict]:
    """Channel breakout over closed candles.

    The same detector for active and building. Confirmation search
    is not limited by the number of candles.
    """
    channel = channel or inp.channel
    assert channel is not None
    threshold = inp.breakout_share * channel.width
    direction: Optional[str] = None
    break_idx: Optional[int] = None
    out_idx: Optional[int] = None

    for i, candle in enumerate(closed):
        if candle.open_ns <= channel.opened_at_ns:
            continue
        close_p = pnl.pnl_price(candle.close, p_ref, inp.leverage)
        upper = channel.upper_at(candle.open_ns, tf_ns)
        lower = upper - channel.width

        if direction is None:
            if close_p - upper > 0.0:
                direction, break_idx = 'up', i
            elif lower - close_p > 0.0:
                direction, break_idx = 'down', i
            else:
                continue
            if direction == 'up' and close_p - upper > threshold:
                out_idx = i
            elif direction == 'down' and lower - close_p > threshold:
                out_idx = i
            if out_idx is not None:
                break
            continue

        if direction == 'up':
            if close_p - upper > threshold:
                out_idx = i
                break
            if close_p <= upper:
                direction, break_idx = None, None
        else:
            if lower - close_p > threshold:
                out_idx = i
                break
            if close_p >= lower:
                direction, break_idx = None, None

    if direction is None or break_idx is None:
        return None

    if out_idx is not None and out_idx < break_idx + 2:
        # confirmation must be at least the third candle from c0
        target = break_idx + 2
        out_idx = target if target < len(closed) else None

    return {
        'direction': direction,
        'break_idx': break_idx,
        'out_idx': out_idx,
        'out_ts': closed[out_idx].open_ns if out_idx is not None else 0,
        'threshold': threshold,
    }


def build_from_breakout(inp: RecalcInput, closed: list[Candle], p_ref: float,
                        tf_ns: int, breakout: dict,
                        base: Optional[Channel] = None,
                        anchor: Optional[dict] = None) -> Optional[Channel]:
    """Channel from c0/c1.

    Initial width is c0..c1. Expansion starts on the candle after c1 and
    lasts 3*(t(c1)-t(c0)); the window is stored on the channel.
    """
    base_channel = base or inp.channel
    assert base_channel is not None
    i0, i1 = breakout['break_idx'], breakout['out_idx']
    if i1 is None or i1 >= len(closed):
        return None
    c1 = closed[i1]
    direction = breakout['direction']

    use_anchor = bool(
        anchor
        and anchor.get('direction') == direction
        and int(anchor.get('ts_ns') or 0) < int(c1.open_ns))
    if use_anchor:
        t0 = int(anchor['ts_ns'])
        level = float(anchor['level'])
        start = next((i for i, c in enumerate(closed)
                      if c.open_ns >= t0), None)
        if start is None:
            return None
    else:
        c0 = closed[i0]
        t0 = int(c0.open_ns)
        start = i0
        level = None

    t1 = int(c1.open_ns)
    steps_total = (t1 - t0) / tf_ns
    if steps_total <= 0.0:
        return None
    max_width = const.MAX_BUILD_WIDTH_FACTOR * max(float(base_channel.width), EPS)
    expand_until = int(t1 + tf_ns
                       + const.BUILD_WIDTH_TIME_FACTOR * (t1 - t0))

    if direction == 'up':
        upper0 = level if use_anchor else base_channel.upper_at(t0, tf_ns)
        h_out = pnl.pnl_price(c1.high, p_ref, inp.leverage)
        slope = (h_out - upper0) / steps_total
        width = 0.0
        for k in range(start, i1 + 1):
            candle = closed[k]
            line = upper0 + slope * ((candle.open_ns - t0) / tf_ns)
            low_p = pnl.pnl_price(candle.low, p_ref, inp.leverage)
            width = max(width, line - low_p)
        width = min(ceil_width(max(width, EPS)), ceil_width(max_width))
        channel = make_channel(t0, upper0, width, slope, inp)
        return replace(channel, confirm_at_ns=t1,
                       expand_until_ns=expand_until,
                       fixed_side='lower', width_limit=max_width)

    lower0 = level if use_anchor else base_channel.lower_at(t0, tf_ns)
    l_out = pnl.pnl_price(c1.low, p_ref, inp.leverage)
    slope = (l_out - lower0) / steps_total
    width = 0.0
    for k in range(start, i1 + 1):
        candle = closed[k]
        line = lower0 + slope * ((candle.open_ns - t0) / tf_ns)
        high_p = pnl.pnl_price(candle.high, p_ref, inp.leverage)
        width = max(width, high_p - line)
    width = min(ceil_width(max(width, EPS)), ceil_width(max_width))
    channel = make_channel(t0, lower0 + width, width, slope, inp)
    return replace(channel, confirm_at_ns=t1,
                   expand_until_ns=expand_until,
                   fixed_side='upper', width_limit=max_width)








# ----------------------------------------------------------------------
# Acceptance: min_series coverage and validity (§3.5, §3.6)
# ----------------------------------------------------------------------
def _inside_count(channel: Channel, closed: list[Candle], p_ref: float,
                  leverage: float, tf_ns: int, min_series: int) -> int:
    """How many of the last `min_series` candles (after channel opening)
    lie entirely inside [lower, upper]."""
    tail = closed[-max(int(min_series), 1):]
    inside = 0
    for candle in tail:
        if candle.open_ns < channel.opened_at_ns:
            continue
        upper = channel.upper_at(candle.open_ns, tf_ns)
        lower = upper - channel.width
        low_p = pnl.pnl_price(candle.low, p_ref, leverage)
        high_p = pnl.pnl_price(candle.high, p_ref, leverage)
        if lower - EPS <= min(low_p, high_p) and max(low_p, high_p) <= upper + EPS:
            inside += 1
    return inside


def _required_shift(channel: Channel, candle: Candle, p_ref: float,
                    leverage: float, tf_ns: int) -> Optional[float]:
    """Minimum frame shift to cover this candle, or None."""
    upper = channel.upper_at(candle.open_ns, tf_ns)
    lower = upper - channel.width
    low_p = pnl.pnl_price(candle.low, p_ref, leverage)
    high_p = pnl.pnl_price(candle.high, p_ref, leverage)
    if high_p > upper + EPS:
        return high_p - upper
    if low_p < lower - EPS:
        return low_p - lower
    return None


def fit_by_shift(channel: Channel, closed: list[Candle], p_ref: float,
                 leverage: float, tf_ns: int, min_series: int,
                 center_shift: int) -> tuple[Channel, int]:
    """Shift the frame to the nearest uncovered candle, at most `k_center` times."""
    fitted = channel
    inside = _inside_count(fitted, closed, p_ref, leverage, tf_ns, min_series)
    tail = closed[-max(int(min_series), 1):]

    for _ in range(max(int(center_shift), 0)):
        if inside >= min_series:
            break
        best: Optional[float] = None
        for candle in tail:
            if candle.open_ns < fitted.opened_at_ns:
                continue
            shift = _required_shift(fitted, candle, p_ref, leverage, tf_ns)
            if shift is None:
                continue
            if best is None or abs(shift) < abs(best):
                best = shift
        if best is None or abs(best) < EPS:
            break

        shifted = replace(
            fitted,
            upper_at_open=fitted.upper_at_open + best,
            lower_at_open=fitted.lower_at_open + best)
        new_inside = _inside_count(
            shifted, closed, p_ref, leverage, tf_ns, min_series)
        if new_inside <= inside:
            # the shift made no progress — do not oscillate
            break
        fitted, inside = shifted, new_inside

    return fitted, inside


def accept_channel(inp: RecalcInput, channel: Channel, closed: list[Candle],
                   p_ref: float, tf_ns: int,
                   allow_shift: bool = True
                   ) -> tuple[Optional[Channel], Optional[str], dict]:
    """Acceptance of a new channel: (channel | None, reason | None, diagnostics).

    `allow_shift=False` — for a breakout channel: its line must
    start at the junction point `c0`; shifting the frame would tear it off.
    """
    channel = _refresh_geometry(channel, inp)
    if not geometry_ok(channel):
        return None, const.STATUS_GEOMETRY_IMPOSSIBLE, {
            'channel_width': channel.width}

    if allow_shift:
        fitted, inside = fit_by_shift(
            channel, closed, p_ref, inp.leverage, tf_ns,
            int(inp.min_series), int(inp.center_shift))
    else:
        fitted = channel
        inside = _inside_count(
            fitted, closed, p_ref, inp.leverage, tf_ns,
            int(inp.min_series))
    tail = closed[-max(int(inp.min_series), 1):]
    post_open = sum(1 for c in tail
                    if c.open_ns >= fitted.opened_at_ns)
    diagnostics = {
        'inside_candles': inside,
        'post_open_candles': post_open,
        'min_series': int(inp.min_series),
        'channel_width': fitted.width,
        'channel_slope': fitted.slope,
    }
    stats = _overlaps(inp, fitted, closed, p_ref, tf_ns)
    raw_long, raw_short = pnl.raw_targets(
        stats.upper, stats.lower, fitted.slope, fitted.drawdown)
    diagnostics.update({
        'upper_overlap': stats.upper,
        'lower_overlap': stats.lower,
        'raw_target_long': raw_long,
        'raw_target_short': raw_short,
    })
    if not pnl.channel_valid(raw_long, raw_short, inp.breakeven_pnl):
        return None, const.STATUS_CHANNEL_INVALID, diagnostics
    return fitted, None, diagnostics


def recalc(inp: RecalcInput) -> RecalcResult:
    """One recalculation (§3.12 of plan v11)."""
    if inp.tf_seconds <= 0:
        return _result(inp, const.ACTION_NONE,
                       const.STATUS_UNSUPPORTED_TIMEFRAME,
                       'timeframe_seconds <= 0')

    tf_ns = inp.tf_seconds * 1_000_000_000
    closed = closed_candles(inp.candles, inp.now_ns, inp.tf_seconds)
    if not closed:
        return _result(inp, const.ACTION_NONE,
                       const.STATUS_INSUFFICIENT_DATA, 'no closed candles')

    if inp.channel is None or inp.p_ref is None:
        return _bootstrap(inp, closed, tf_ns)

    return _advance(inp, closed, tf_ns)


def _rebuild_anchor(inp: RecalcInput, channel: Channel,
                    closed: list[Candle]) -> int:
    """Start of the confirmation window, but not earlier than the active channel opened."""
    n = max(int(inp.min_series), 1)
    start = closed[-min(n, len(closed))].open_ns
    return max(int(start), int(channel.opened_at_ns))


def _building_shape(inp: RecalcInput, old: Channel, building: Channel,
                   tf_ns: int) -> Optional[tuple[str, str]]:
    """Pinned building side and the expansion side."""
    if building.fixed_side in ('lower', 'upper'):
        return building.fixed_side, (
            'up' if building.fixed_side == 'lower' else 'down')
    upper_old = old.upper_at(building.opened_at_ns, tf_ns)
    lower_old = old.lower_at(building.opened_at_ns, tf_ns)
    if abs(building.lower_at_open - upper_old) <= 1e-6:
        return 'lower', 'up'
    if abs(building.upper_at_open - lower_old) <= 1e-6:
        return 'upper', 'down'
    if abs(building.upper_at_open - upper_old) <= 1e-6:
        return 'upper', 'down'
    if abs(building.lower_at_open - lower_old) <= 1e-6:
        return 'lower', 'up'
    return None


def _expand_building(inp: RecalcInput, old: Channel, building: Channel,
                     closed: list[Candle], p_ref: float,
                     tf_ns: int) -> Channel:
    """Expand building width in its stored post-confirmation window."""
    shape = _building_shape(inp, old, building, tf_ns)
    if shape is None:
        return building
    fixed_side, _expand_direction = shape

    confirm_ts = int(building.confirm_at_ns or 0)
    expand_until = int(building.expand_until_ns or 0)
    if confirm_ts > 0 and expand_until > 0:
        start_ns = confirm_ts + tf_ns
        end_ns = expand_until
    else:
        deadline: Optional[int] = None
        breakout = detect_breakout(inp, closed, p_ref, tf_ns)
        if breakout is not None and breakout['out_idx'] is not None:
            c0 = closed[breakout['break_idx']]
            c1 = closed[breakout['out_idx']]
            if int(c0.open_ns) == int(building.opened_at_ns):
                deadline = (int(c1.open_ns) + tf_ns
                            + const.BUILD_WIDTH_TIME_FACTOR
                            * (int(c1.open_ns) - int(c0.open_ns)))
        start_ns = int(building.opened_at_ns)
        end_ns = deadline or 0

    slope = float(building.slope)
    fixed0 = (float(building.lower_at_open) if fixed_side == 'lower'
              else float(building.upper_at_open))

    width = float(building.width)
    for candle in closed:
        if candle.open_ns < start_ns:
            continue
        if end_ns and candle.open_ns > end_ns:
            break
        line = fixed0 + slope * (
            (candle.open_ns - building.opened_at_ns) / tf_ns)
        high_p = pnl.pnl_price(candle.high, p_ref, inp.leverage)
        low_p = pnl.pnl_price(candle.low, p_ref, inp.leverage)
        if fixed_side == 'lower':
            width = max(width, high_p - line)
        else:
            width = max(width, line - low_p)

    cap = (float(building.width_limit)
           if building.width_limit > 0
           else const.MAX_BUILD_WIDTH_FACTOR * max(float(old.width), EPS))
    width = min(ceil_width(max(width, EPS)), ceil_width(cap))
    if width <= building.width + EPS:
        return building

    upper = fixed0 + width if fixed_side == 'lower' else fixed0
    expanded = make_channel(building.opened_at_ns, upper, width, slope, inp)
    return replace(expanded, state=const.STATE_BUILDING,
                   confirm_at_ns=building.confirm_at_ns,
                   expand_until_ns=building.expand_until_ns,
                   fixed_side=building.fixed_side,
                   width_limit=building.width_limit)



def _advance(inp: RecalcInput, closed: list[Candle],
             tf_ns: int) -> RecalcResult:
    p_ref = float(inp.p_ref or 0.0)
    if p_ref <= 0.0:
        return _result(inp, const.ACTION_NONE,
                       const.STATUS_INSUFFICIENT_DATA,
                       'invalid normalization reference price')

    channel = inp.channel
    assert channel is not None

    last_open_ns = closed[-1].open_ns
    pending = int(inp.pending_until_ns or 0)
    pending_active = pending > last_open_ns
    stale = _is_stale(channel, closed, p_ref, inp.leverage, tf_ns,
                      int(inp.stale_candles or 0))
    active_state = state_for(inp, channel, closed, p_ref, tf_ns)

    # building: first expand width, then look for its own c0/c1.
    building = max(
        (c for c in inp.chain
         if c is not None and c.state == const.STATE_BUILDING),
        key=lambda c: int(c.opened_at_ns), default=None)
    if building is not None:
        expanded = _expand_building(
            inp, channel, building, closed, p_ref, tf_ns)
        building_break = detect_breakout(
            inp, closed, p_ref, tf_ns, channel=expanded)
        if (building_break is not None
                and building_break['out_idx'] is not None
                and building_break['out_ts'] != inp.last_out_ts):
            return _try_breakout(
                inp, channel, closed, p_ref, tf_ns, building_break,
                base=expanded)
        if expanded is not building:
            # keep status active: building must not make
            # an invalid active valid again.
            return _result(
                inp, const.ACTION_NONE, active_state['status'],
                'building expanded', channel=expanded,
                parameters=active_state['parameters'],
                diagnostics=active_state['diagnostics'],
                pending_until_ns=0)

    # 0) stale
    if not pending_active and stale:
        return _rebuild_stale(inp, channel, closed, p_ref, tf_ns)

    # 1) active breakout
    breakout = detect_breakout(inp, closed, p_ref, tf_ns)
    if breakout is not None:
        if breakout['out_idx'] is None:
            return _result(
                inp, const.ACTION_NONE, const.STATUS_BUILDING,
                'boundary broken, no confirmation',
                parameters=active_state['parameters'],
                diagnostics=active_state['diagnostics'],
                pending_until_ns=0)

        if breakout['out_ts'] != inp.last_out_ts:
            if pending and not pending_active:
                return _result(
                    inp, const.ACTION_NONE,
                    const.STATUS_BUILDING_REFUSED,
                    const.REASON_BREAKOUT_TIMEOUT,
                    parameters=active_state['parameters'],
                    diagnostics=active_state['diagnostics'],
                    last_out_ts=breakout['out_ts'],
                    pending_until_ns=0)
            return _try_breakout(inp, channel, closed, p_ref, tf_ns, breakout)

    # 2) validity
    if not active_state['valid']:
        return _rebuild_invalid(
            inp, channel, closed, p_ref, tf_ns, active_state)

    return _result(inp, const.ACTION_NONE, active_state['status'], None,
                   parameters=active_state['parameters'],
                   diagnostics=active_state['diagnostics'],
                   pending_until_ns=0)



def _try_breakout(inp: RecalcInput, channel: Channel, closed: list[Candle],
                  p_ref: float, tf_ns: int, breakout: dict,
                  base: Optional[Channel] = None) -> RecalcResult:
    """Handle a confirmed breakout, including build from build."""
    base_channel = base or channel
    candidate = build_from_breakout(
        inp, closed, p_ref, tf_ns, breakout, base=base_channel,
        anchor=inp.breakout_anchor)
    reason: Optional[str] = 'build_failed'
    diag: dict = {}
    if candidate is not None:
        accepted, reason, diag = accept_channel(
            inp, candidate, closed, p_ref, tf_ns, allow_shift=False)
        if accepted is not None:
            state = state_for(inp, accepted, closed, p_ref, tf_ns)
            return _result(
                inp, const.ACTION_NEW_CHANNEL, state['status'], None,
                channel=accepted,
                deactivate=channel.id,
                parameters=state['parameters'],
                diagnostics=state['diagnostics'],
                last_out_ts=breakout['out_ts'],
                closed_at_ns=accepted.opened_at_ns,
                p_ref=p_ref,
                pending_until_ns=0)

    state = state_for(inp, channel, closed, p_ref, tf_ns)
    if diag:
        state['diagnostics'].update(diag)
    building = (replace(candidate, state=const.STATE_BUILDING)
                if candidate is not None else None)

    pending_until = 0
    last_out_ts = int(breakout['out_ts'])

    return _result(
        inp, const.ACTION_NONE, const.STATUS_BUILDING_REFUSED, reason,
        channel=building,
        parameters=state['parameters'],
        diagnostics=state['diagnostics'],
        last_out_ts=last_out_ts,
        pending_until_ns=pending_until)




def _regression_slope(closed: list[Candle], p_ref: float,
                      leverage: float) -> float:
    """Regression slope over shadow midpoints of the last window."""
    window = closed[-const.W_PROV_STEPS:]
    if len(window) < 2:
        return 0.0
    xs = [float(i) for i in range(len(window))]
    mids = [(pnl.pnl_price(c.low, p_ref, leverage)
             + pnl.pnl_price(c.high, p_ref, leverage)) / 2.0
            for c in window]
    return _linear_slope(xs, mids)


def _anchored_building(inp: RecalcInput, old: Channel, tf_ns: int,
                       mode: str, direction: str) -> Optional[Channel]:
    """Find a building of the same mode tied to the old line."""
    found: Optional[Channel] = None
    for candidate in inp.chain:
        if candidate is None or candidate.state != const.STATE_BUILDING:
            continue
        if candidate.opened_at_ns < old.opened_at_ns:
            continue
        upper_old = old.upper_at(candidate.opened_at_ns, tf_ns)
        lower_old = old.lower_at(candidate.opened_at_ns, tf_ns)
        matched = False
        if direction == 'up':
            matched = (
                (mode == 'outside'
                 and abs(candidate.lower_at_open - upper_old) <= 1e-6)
                or (mode == 'inside'
                    and abs(candidate.upper_at_open - upper_old) <= 1e-6))
        else:
            matched = (
                (mode == 'outside'
                 and abs(candidate.upper_at_open - lower_old) <= 1e-6)
                or (mode == 'inside'
                    and abs(candidate.lower_at_open - lower_old) <= 1e-6))
        if matched and (found is None
                        or candidate.opened_at_ns > found.opened_at_ns):
            found = candidate
    return found


def _rebuild_event(inp: RecalcInput, old: Channel, closed: list[Candle],
                   p_ref: float, tf_ns: int,
                   stale: bool) -> tuple[int, str, str]:
    """Start point, mode (inside/outside) and rebuild side."""
    if stale:
        k = min(max(int(inp.stale_candles), 1), len(closed))
        anchor_ns = int(closed[-k].open_ns)
    else:
        anchor_ns = int(closed[-1].open_ns)
    anchor_ns = max(anchor_ns, int(old.opened_at_ns))

    last = closed[-1]
    close_p = pnl.pnl_price(last.close, p_ref, inp.leverage)
    upper = old.upper_at(last.open_ns, tf_ns)
    lower = old.lower_at(last.open_ns, tf_ns)
    center = (upper + lower) / 2.0
    if close_p > upper:
        return anchor_ns, 'outside', 'up'
    if close_p < lower:
        return anchor_ns, 'outside', 'down'
    return anchor_ns, 'inside', ('up' if close_p >= center else 'down')


def build_from_old_line(inp: RecalcInput, old: Channel,
                        closed: list[Candle], p_ref: float, tf_ns: int,
                        anchor_ns: int, mode: str, direction: str,
                        building: Optional[Channel] = None
                        ) -> Optional[Channel]:
    """New channel from the old line; width is limited by W."""
    if mode not in ('inside', 'outside') or direction not in ('up', 'down'):
        return None

    if building is not None:
        anchor_ns = int(building.opened_at_ns)
        slope = float(building.slope)
        width = float(building.width)
        if direction == 'up':
            boundary = (float(building.lower_at_open)
                        if mode == 'outside' else float(building.upper_at_open))
        else:
            boundary = (float(building.upper_at_open)
                        if mode == 'outside' else float(building.lower_at_open))
    else:
        anchor_ns = max(int(anchor_ns), int(old.opened_at_ns))
        slope = _regression_slope(closed, p_ref, inp.leverage)
        boundary = (old.upper_at(anchor_ns, tf_ns) if direction == 'up'
                    else old.lower_at(anchor_ns, tf_ns))
        width = 0.0

    start = next((i for i, c in enumerate(closed)
                  if c.open_ns >= anchor_ns), None)
    if start is None:
        return None

    for candle in closed[start:]:
        line = boundary + slope * ((candle.open_ns - anchor_ns) / tf_ns)
        high_p = pnl.pnl_price(candle.high, p_ref, inp.leverage)
        low_p = pnl.pnl_price(candle.low, p_ref, inp.leverage)
        if direction == 'up':
            width = max(width, (high_p - line) if mode == 'outside'
                        else (line - low_p))
        else:
            width = max(width, (line - low_p) if mode == 'outside'
                        else (high_p - line))

    max_width = const.MAX_BUILD_WIDTH_FACTOR * max(float(old.width), EPS)
    width = min(ceil_width(max(width, EPS)), ceil_width(max_width))
    if direction == 'up':
        upper = boundary + width if mode == 'outside' else boundary
    else:
        upper = boundary if mode == 'outside' else boundary + width
    channel = make_channel(anchor_ns, upper, width, slope, inp)
    fixed = ('lower' if direction == 'up' and mode == 'outside'
             else 'upper' if direction == 'up'
             else 'upper' if mode == 'outside' else 'lower')
    return replace(channel, fixed_side=fixed, width_limit=max_width)




def _rebuild_stale(inp: RecalcInput, channel: Channel, closed: list[Candle],
                   p_ref: float, tf_ns: int) -> RecalcResult:
    """Stale: new channel from the previous line, width accumulates."""
    anchor_ns, mode, direction = _rebuild_event(
        inp, channel, closed, p_ref, tf_ns, stale=True)
    building = _anchored_building(inp, channel, tf_ns, mode, direction)
    if building is not None:
        anchor_ns = int(building.opened_at_ns)

    candidate = build_from_old_line(
        inp, channel, closed, p_ref, tf_ns,
        anchor_ns, mode, direction, building)
    if candidate is None:
        return _result(
            inp, const.ACTION_NONE, const.STATUS_INSUFFICIENT_DATA,
            'stale_no_candidate', pending_until_ns=0)

    accepted, reason, diag = accept_channel(
        inp, candidate, closed, p_ref, tf_ns, allow_shift=False)
    if accepted is not None:
        state = state_for(inp, accepted, closed, p_ref, tf_ns)
        return _result(
            inp, const.ACTION_REBUILD, state['status'], 'stale_rebuild',
            channel=accepted,
            deactivate=channel.id,
            parameters=state['parameters'],
            diagnostics=state['diagnostics'],
            closed_at_ns=accepted.opened_at_ns,
            p_ref=p_ref)

    state = state_for(inp, channel, closed, p_ref, tf_ns)
    diagnostics = dict(state['diagnostics'])
    diagnostics.update(diag or {})
    diagnostics['stale'] = True
    diagnostics['rebuild'] = reason
    building = replace(candidate, state=const.STATE_BUILDING)
    return _result(
        inp, const.ACTION_NONE, const.STATUS_CHANNEL_INVALID,
        'stale_rebuild_refused',
        channel=building,
        parameters=state['parameters'],
        diagnostics=diagnostics)



def _rebuild_invalid(inp: RecalcInput, channel: Channel,
                     closed: list[Candle], p_ref: float, tf_ns: int,
                     state: dict) -> RecalcResult:
    """§3.9: new channel from the previous line, width accumulates."""
    anchor_ns, mode, direction = _rebuild_event(
        inp, channel, closed, p_ref, tf_ns, stale=False)
    building = _anchored_building(inp, channel, tf_ns, mode, direction)
    if building is not None:
        anchor_ns = int(building.opened_at_ns)

    candidate = build_from_old_line(
        inp, channel, closed, p_ref, tf_ns,
        anchor_ns, mode, direction, building)
    building_out: Optional[Channel] = None
    if candidate is not None:
        accepted, reason, diag = accept_channel(
            inp, candidate, closed, p_ref, tf_ns, allow_shift=False)
        if accepted is not None:
            rebuilt = state_for(inp, accepted, closed, p_ref, tf_ns)
            return _result(
                inp, const.ACTION_REBUILD, rebuilt['status'], None,
                channel=accepted,
                deactivate=channel.id,
                parameters=rebuilt['parameters'],
                diagnostics=rebuilt['diagnostics'],
                closed_at_ns=accepted.opened_at_ns,
                p_ref=p_ref)
        building_out = replace(candidate, state=const.STATE_BUILDING)
    else:
        reason = 'no_candidate'

    diagnostics = dict(state['diagnostics'])
    diagnostics['rebuild'] = reason
    return _result(
        inp, const.ACTION_NONE, const.STATUS_CHANNEL_INVALID,
        'both sides below the breakeven threshold',
        channel=building_out,
        parameters=state['parameters'],
        diagnostics=diagnostics)


