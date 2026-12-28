# modules/grid_analyst/lib/channels.py
# Copyright (c) 2026 sergson (https://github.com/sergson)
# Licensed under GNU General Public License v3.0
# DISCLAIMER: Trading cryptocurrencies involves significant risk.
# This software is for educational purposes only. Use at your own risk.
# v 0.6.0.1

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
        breakout_anchor_level=pnl.affine(
            channel.breakout_anchor_level, scale, shift),
        breakout_level=pnl.affine(channel.breakout_level, scale, shift),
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
        closed, p_ref, inp.leverage, resolver, inp.edge_dead_zone)


# ----------------------------------------------------------------------
# Parameter output
# ----------------------------------------------------------------------
def build_parameters(inp: RecalcInput, channel: Channel, o_up: float,
                     o_down: float, p: float, c: float,
                     low_sample: bool) -> tuple[dict, dict]:
    """Side sets in contract terms + diagnostics for the card."""
    t_long, t_short = pnl.side_targets(
        o_up, o_down, channel.slope, channel.drawdown, c, inp.beta_tf)
    raw_long, raw_short = pnl.raw_targets(
        o_up, o_down, channel.slope, channel.drawdown, inp.beta_tf)
    geo = geometry_ok(channel)
    # NEW: a geometrically impossible channel cannot be "valid",
    # otherwise B6 would report ok with A <= 0 / Q <= 0
    is_channel_valid = pnl.channel_valid(
        raw_long, raw_short, inp.breakeven_pnl) and geo

    parameters: dict = {}
    dead_zone = (p < inp.edge_dead_zone
                 or p > 1.0 - inp.edge_dead_zone)
    for side, target in (('long', t_long), ('short', t_short)):
        reasons = []
        if not geo:
            reasons.append(const.STATUS_GEOMETRY_IMPOSSIBLE)
        if target < inp.breakeven_pnl:
            reasons.append('target_below_breakeven')
        if dead_zone:
            reasons.append(const.REASON_PRICE_DEAD_ZONE)
        elif not pnl.side_in_zone(
                side, p, inp.edge_dead_zone,
                inp.long_zone_upper, inp.short_zone_lower):
            reasons.append(
                const.REASON_PRICE_OUTSIDE_LONG_ZONE
                if side == 'long'
                else const.REASON_PRICE_OUTSIDE_SHORT_ZONE)
        own_allowed = not reasons
        parameters[side] = {
            'allowed': own_allowed,
            'deny_reason': ','.join(reasons) if reasons else None,
            'own_allowed': own_allowed,
            'own_deny_reason': ','.join(reasons) if reasons else None,
            'source_allowed': False,
            'source_status': const.SOURCE_STATUS_NONE,
            'source_logic': const.DEFAULT_SOURCE_LOGIC,
            'source_bot_id': None,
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


def _logic_result(op: str, own: bool, source: bool) -> bool:
    if op == const.LOGIC_OR:
        return own or source
    if op == const.LOGIC_NOT:
        return not source
    if op == const.LOGIC_XOR:
        return own != source
    return own and source


def apply_side_source(parameters: dict, source_payload: Optional[dict],
                      source_status: str, source_bot_id: Optional[int],
                      logic_long: str, logic_short: str) -> dict:
    """Apply the selected source analyst via the final truth-table layer.

    `own_allowed` is the bot's own result before this layer.  The layer is
    intentionally independent of the reasons for a denial: it works only
    with the two booleans.  If the source is absent/unavailable/stale the
    logic is ignored and the own result is used.
    """
    if source_status not in (
            const.SOURCE_STATUS_NONE, const.SOURCE_STATUS_OK,
            const.SOURCE_STATUS_UNAVAILABLE, const.SOURCE_STATUS_STALE):
        source_status = const.SOURCE_STATUS_UNAVAILABLE
    source_ok = source_status == const.SOURCE_STATUS_OK
    source_readable = source_status in (
        const.SOURCE_STATUS_OK, const.SOURCE_STATUS_STALE)
    src = source_payload if isinstance(source_payload, dict) else {}
    result = {}
    for side, logic in (('long', logic_long), ('short', logic_short)):
        if logic not in const.LOGIC_OPS:
            logic = const.DEFAULT_SOURCE_LOGIC
        row = dict(parameters.get(side) or {'allowed': False})
        own = bool(row.get('allowed'))
        own_reason = row.get('deny_reason')
        source_side = src.get(side) if src else None
        source_allowed = (
            bool((source_side or {}).get('allowed'))
            if source_readable and isinstance(source_side, dict) else False)
        final = (_logic_result(logic, own, source_allowed)
                 if source_ok else own)
        row['own_allowed'] = own
        row['own_deny_reason'] = own_reason
        row['source_allowed'] = source_allowed
        row['source_status'] = source_status
        row['source_logic'] = logic
        row['source_bot_id'] = source_bot_id
        row['allowed'] = final
        if final:
            row['deny_reason'] = None
        elif not own:
            row['deny_reason'] = own_reason
        else:
            row['deny_reason'] = const.REASON_SOURCE_LOGIC_DENIED
        result[side] = row
    return result



def _result(inp: RecalcInput, action: str, status: str,
            reason: Optional[str] = None,
            channel: Optional[Channel] = None,
            deactivate: Optional[int] = None,
            parameters: Optional[dict] = None,
            diagnostics: Optional[dict] = None,
            last_out_ts: Optional[int] = None,
            closed_at_ns: Optional[int] = None,
            p_ref: Optional[float] = None,
            pending_until_ns: int = 0,
            close_channel_id: Optional[int] = None,
            close_channel_at_ns: Optional[int] = None,
            breakout: Optional[dict] = None,
            cancel_breakout: bool = False,
            drop_building_id: Optional[int] = None) -> RecalcResult:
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
        close_channel_id=close_channel_id,
        close_channel_at_ns=close_channel_at_ns,
        pending_until_ns=pending_until_ns,
        breakout=breakout,
        cancel_breakout=cancel_breakout,
        drop_building_id=drop_building_id,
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

    Breakout is detected by candle high/low. The confirmation candle c1 is
    not earlier than break_idx + BREAKOUT_CONFIRM_OFFSET. The width window
    is only complete after c1 + BREAKOUT_WIDTH_TAIL, so out_idx is returned
    only when that candle is closed.
    """
    channel = channel or inp.channel
    assert channel is not None
    threshold = inp.breakout_share * channel.width
    direction: Optional[str] = None
    break_idx: Optional[int] = None
    out_idx: Optional[int] = None
    breakout_price: Optional[float] = None

    for i, candle in enumerate(closed):
        if candle.open_ns <= channel.opened_at_ns:
            continue
        high_p = pnl.pnl_price(candle.high, p_ref, inp.leverage)
        low_p = pnl.pnl_price(candle.low, p_ref, inp.leverage)
        upper = channel.upper_at(candle.open_ns, tf_ns)
        lower = upper - channel.width

        if direction is None:
            up_pen = high_p - upper
            down_pen = lower - low_p
            if up_pen > 0.0 and down_pen > 0.0:
                if up_pen >= down_pen:
                    direction, break_idx, breakout_price = 'up', i, upper
                else:
                    direction, break_idx, breakout_price = 'down', i, lower
            elif up_pen > 0.0:
                direction, break_idx, breakout_price = 'up', i, upper
            elif down_pen > 0.0:
                direction, break_idx, breakout_price = 'down', i, lower
            else:
                continue
            continue

        if i < break_idx + const.BREAKOUT_CONFIRM_OFFSET:
            if direction == 'up':
                if high_p <= upper:
                    direction, break_idx, breakout_price = None, None, None
            else:
                if low_p >= lower:
                    direction, break_idx, breakout_price = None, None, None
            continue

        if direction == 'up':
            if high_p - breakout_price > threshold:
                out_idx = i
                break
            if high_p <= upper:
                direction, break_idx, breakout_price = None, None, None
        else:
            if breakout_price - low_p > threshold:
                out_idx = i
                break
            if low_p >= lower:
                direction, break_idx, breakout_price = None, None, None

    if direction is None or break_idx is None:
        return None

    if (out_idx is not None
            and out_idx + const.BREAKOUT_WIDTH_TAIL >= len(closed)):
        out_idx = None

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
    """Build the channel from c0/c1 and the candle before c0.

    The line starts on the old channel boundary one candle before breakout
    (c0 + BREAKOUT_FIRST_POINT_OFFSET). The breakout candle c0 is retained
    as the reference breakout point. Width is measured over the window from
    that first point through c1 + BREAKOUT_WIDTH_TAIL.
    """
    base_channel = base or inp.channel
    assert base_channel is not None
    i0, i1 = breakout['break_idx'], breakout['out_idx']
    if i1 is None or i1 >= len(closed):
        return None
    start = i0 + const.BREAKOUT_FIRST_POINT_OFFSET
    if start < 0:
        return None
    if i1 + const.BREAKOUT_WIDTH_TAIL >= len(closed):
        return None

    c0 = closed[i0]
    c1 = closed[i1]
    first = closed[start]
    direction = breakout['direction']

    t_break = int(c0.open_ns)
    t0 = int(first.open_ns)
    t1 = int(c1.open_ns)
    steps_total = (t1 - t0) / tf_ns
    if steps_total <= 0.0:
        return None

    max_width = const.MAX_BUILD_WIDTH_FACTOR * max(
        float(base_channel.width), EPS)
    expand_until = int(
        t1 + tf_ns
        + const.BUILD_WIDTH_TIME_FACTOR * (t1 - t_break))
    end = i1 + const.BREAKOUT_WIDTH_TAIL

    if direction == 'up':
        upper0 = base_channel.upper_at(t0, tf_ns)
        h_out = pnl.pnl_price(c1.high, p_ref, inp.leverage)
        slope = (h_out - upper0) / steps_total
        detrended_low = None
        for k in range(start, end + 1):
            candle = closed[k]
            low_p = pnl.pnl_price(candle.low, p_ref, inp.leverage)
            x = (candle.open_ns - t0) / tf_ns
            value = low_p - slope * x
            if detrended_low is None or value < detrended_low:
                detrended_low = value
        width = max(upper0 - detrended_low, EPS)
        width = min(ceil_width(width), ceil_width(max_width))
        channel = make_channel(t0, upper0, width, slope, inp)
        return replace(channel, confirm_at_ns=t1,
                       expand_until_ns=expand_until,
                       fixed_side='upper', width_limit=max_width)

    lower0 = base_channel.lower_at(t0, tf_ns)
    l_out = pnl.pnl_price(c1.low, p_ref, inp.leverage)
    slope = (l_out - lower0) / steps_total
    detrended_high = None
    for k in range(start, end + 1):
        candle = closed[k]
        high_p = pnl.pnl_price(candle.high, p_ref, inp.leverage)
        x = (candle.open_ns - t0) / tf_ns
        value = high_p - slope * x
        if detrended_high is None or value > detrended_high:
            detrended_high = value
    width = max(detrended_high - lower0, EPS)
    width = min(ceil_width(width), ceil_width(max_width))
    channel = make_channel(t0, lower0 + width, width, slope, inp)
    return replace(channel, confirm_at_ns=t1,
                   expand_until_ns=expand_until,
                   fixed_side='lower', width_limit=max_width)










# ----------------------------------------------------------------------
# Regression channel construction
# ----------------------------------------------------------------------
def _regression_window(old: Channel, candles: list[Candle]) -> Optional[list[Candle]]:
    """Window from half the active channel length through the freshest candle."""
    start = None
    for i, candle in enumerate(candles):
        if candle.open_ns >= old.opened_at_ns:
            start = i
            break
    if start is None:
        return None
    active_len = len(candles) - start
    if active_len <= 0:
        return None
    window_len = max(
        const.REGRESSION_FALLBACK_WINDOW,
        active_len // max(int(const.REGRESSION_WINDOW_DIVISOR), 1))
    if window_len < const.REGRESSION_MIN_WINDOW:
        return None
    if window_len > len(candles):
        return None
    return candles[-window_len:]


def _regression_slope_window(window: list[Candle], p_ref: float,
                             leverage: float) -> float:
    if len(window) < 2:
        return 0.0
    xs = [float(i) for i in range(len(window))]
    mids = [(pnl.pnl_price(c.low, p_ref, leverage)
             + pnl.pnl_price(c.high, p_ref, leverage)) / 2.0
            for c in window]
    return _linear_slope(xs, mids)


def _stored_regression_breakout(channel: Channel) -> Optional[dict]:
    """B point persisted on the channel row, if any."""
    if (not channel.breakout_at_ns
            or channel.breakout_direction not in ('up', 'down')):
        return None
    return {
        'direction': channel.breakout_direction,
        'break_ts': int(channel.breakout_at_ns),
        'level': float(channel.breakout_level),
        'confirm_ts': int(channel.breakout_confirm_at_ns or 0),
    }


def _breakout_payload(event: Optional[dict],
                     channel: Optional[Channel] = None) -> Optional[dict]:
    if not event or not event.get('direction'):
        return None
    anchor_at = 0
    anchor_level = 0.0
    if (channel is not None
            and int(channel.breakout_at_ns or 0) == int(event['break_ts'])
            and channel.breakout_direction == event['direction']):
        anchor_at = int(channel.breakout_anchor_at_ns or 0)
        anchor_level = float(channel.breakout_anchor_level or 0.0)
    return {
        'at_ns': int(event['break_ts']),
        'level': float(event['level']),
        'direction': str(event['direction']),
        'confirm_at_ns': int(event.get('confirm_ts') or 0),
        'anchor_at_ns': anchor_at,
        'anchor_level': anchor_level,
    }


def detect_regression_breakout(inp: RecalcInput, candles: list[Candle],
                               p_ref: float, tf_ns: int,
                               channel: Optional[Channel] = None) -> dict:
    """Scan raw candles for B, confirmation and return-past-line cancellation.

    B is the first candle/time whose high/low crosses the active line. B.price
    is the active boundary at the candle open, not the candle high/low.
    For an up breakout, B is cancelled when a later candle closes below the
    broken upper line; for a down breakout, when it closes above the broken
    lower line. The B candle itself is skipped. Once cancelled, the scan
    continues and can find the next first exit.

    The returned dict always exists. A candidate is present when direction is
    non-empty; confirmed is true when the 1/3 threshold was reached, or when
    the minimum-channel-length TTL has elapsed while B is still pending.
    cancelled tells the caller that a previously stored/candidate B was
    invalidated.
    """
    channel = channel or inp.channel
    if channel is None:
        return {
            'direction': '', 'break_idx': None, 'break_ts': 0,
            'level': 0.0, 'confirm_ts': 0, 'out_ts': 0,
            'confirmed': False, 'cancelled': False, 'threshold': 0.0,
        }
    threshold = inp.breakout_share * channel.width
    stored = _stored_regression_breakout(channel)

    direction: Optional[str] = None
    break_idx: Optional[int] = None
    level: Optional[float] = None
    break_ts = 0
    confirm_ts = 0
    extreme: Optional[float] = None
    cancelled = False
    start_idx = 0
    stored_idx: Optional[int] = None

    if stored:
        direction = stored['direction']
        level = stored['level']
        break_ts = stored['break_ts']
        confirm_ts = stored['confirm_ts']
        stored_idx = next(
            (i for i, candle in enumerate(candles)
             if int(candle.open_ns) == int(break_ts)), None)
        if stored_idx is not None:
            break_idx = stored_idx
            start_idx = stored_idx
        else:
            start_idx = next(
                (i for i, candle in enumerate(candles)
                 if int(candle.open_ns) >= int(break_ts)), len(candles))

    for i in range(start_idx, len(candles)):
        candle = candles[i]
        if candle.open_ns <= channel.opened_at_ns:
            continue
        high_p = pnl.pnl_price(candle.high, p_ref, inp.leverage)
        low_p = pnl.pnl_price(candle.low, p_ref, inp.leverage)
        upper = channel.upper_at(candle.open_ns, tf_ns)
        lower = upper - channel.width

        if direction is None:
            up_pen = high_p - upper
            down_pen = lower - low_p
            if up_pen > 0.0 and down_pen <= 0.0:
                direction, break_idx, level = 'up', i, upper
                break_ts = int(candle.open_ns)
                confirm_ts = 0
                extreme = high_p
            elif down_pen > 0.0 and up_pen <= 0.0:
                direction, break_idx, level = 'down', i, lower
                break_ts = int(candle.open_ns)
                confirm_ts = 0
                extreme = low_p
            elif up_pen > 0.0 and down_pen > 0.0:
                if up_pen >= down_pen:
                    direction, break_idx, level = 'up', i, upper
                    extreme = high_p
                else:
                    direction, break_idx, level = 'down', i, lower
                    extreme = low_p
                break_ts = int(candle.open_ns)
                confirm_ts = 0
            else:
                continue
            if direction == 'up':
                if extreme - level > threshold:
                    confirm_ts = int(candle.open_ns)
            else:
                if level - extreme > threshold:
                    confirm_ts = int(candle.open_ns)
            continue

        # A close back across the broken line cancels B.
        # The B candle itself is skipped.
        if i != stored_idx:
            close_p = pnl.pnl_price(candle.close, p_ref, inp.leverage)
            returned = (
                (direction == 'up' and close_p < upper - EPS)
                or (direction == 'down' and close_p > lower + EPS)
            )
            if returned:
                cancelled = True
                direction, break_idx, level = None, None, None
                break_ts = 0
                confirm_ts = 0
                extreme = None
                stored_idx = None
                continue

        if direction == 'up':
            extreme = high_p if extreme is None else max(extreme, high_p)
            if not confirm_ts and extreme - level > threshold:
                confirm_ts = int(candle.open_ns)
        else:
            extreme = low_p if extreme is None else min(extreme, low_p)
            if not confirm_ts and level - extreme > threshold:
                confirm_ts = int(candle.open_ns)

    # TTL: the minimum channel length is the second confirmation criterion.
    # It applies only while the found B is still pending; an earlier full
    # return has already cancelled it above.
    if direction and break_ts and not confirm_ts and candles:
        ttl_steps = max(int(inp.min_series or 0), 1)
        ttl_ts = int(break_ts) + ttl_steps * tf_ns
        if int(candles[-1].open_ns) >= ttl_ts:
            confirm_ts = ttl_ts

    return {
        'direction': direction or '',
        'break_idx': break_idx,
        'break_ts': int(break_ts or 0),
        'level': float(level or 0.0),
        'confirm_ts': int(confirm_ts or 0),
        'out_ts': int(confirm_ts or 0),
        'confirmed': bool(direction and confirm_ts),
        'cancelled': cancelled,
        'threshold': threshold,
    }


def _find_breakout_building(inp: RecalcInput, direction: str,
                            break_ts: int) -> Optional[Channel]:
    found: Optional[Channel] = None
    for candidate in inp.chain:
        if candidate is None or candidate.state != const.STATE_BUILDING:
            continue
        if candidate.closed_at_ns is not None:
            continue
        if (candidate.breakout_at_ns == int(break_ts)
                and candidate.breakout_direction == direction):
            if found is None or candidate.id:
                found = candidate
    return found


def _find_any_breakout_building(inp: RecalcInput,
                                break_ts: int) -> Optional[Channel]:
    found: Optional[Channel] = None
    for candidate in inp.chain:
        if candidate is None or candidate.state != const.STATE_BUILDING:
            continue
        if candidate.closed_at_ns is not None:
            continue
        if candidate.breakout_at_ns == int(break_ts):
            if found is None or candidate.id:
                found = candidate
    return found


def _regression_pinned_fit(candidate: Channel, candles: list[Candle],
                           p_ref: float, leverage: float,
                           tf_ns: int) -> bool:
    """True when the pinned boundary contains all price from B_anchor onward."""
    direction = candidate.breakout_direction
    for candle in candles:
        if candle.open_ns < candidate.opened_at_ns:
            continue
        high_p = pnl.pnl_price(candle.high, p_ref, leverage)
        low_p = pnl.pnl_price(candle.low, p_ref, leverage)
        upper = candidate.upper_at(candle.open_ns, tf_ns)
        lower = upper - candidate.width
        if direction == 'up':
            if high_p > upper + EPS:
                return False
        else:
            if low_p < lower - EPS:
                return False
    return True


def build_from_regression_breakout(inp: RecalcInput, candles: list[Candle],
                                   p_ref: float, tf_ns: int, event: dict,
                                   base: Optional[Channel] = None
                                   ) -> Optional[Channel]:
    old = base or inp.channel
    if old is None or not event or tf_ns <= 0:
        return None
    window = _regression_window(old, candles)
    if window is None:
        return None
    direction = event['direction']
    b0_ts = int(event['break_ts'])
    b0_level = float(event['level'])
    if direction not in ('up', 'down') or not b0_ts:
        return None
    confirm_ts = int(event.get('confirm_ts') or 0)
    slope = _regression_slope_window(window, p_ref, inp.leverage)
    max_width = const.MAX_BUILD_WIDTH_FACTOR * max(float(old.width), EPS)

    max_steps = int((b0_ts - int(old.opened_at_ns)) / tf_ns)
    if max_steps < 1:
        return None

    for steps in range(1, max_steps + 1):
        anchor_ts = b0_ts - steps * tf_ns
        if direction == 'up':
            anchor_level = old.upper_at(anchor_ts, tf_ns)
            width = 0.0
            for candle in window:
                x = (candle.open_ns - anchor_ts) / tf_ns
                line = anchor_level + slope * x
                low_p = pnl.pnl_price(candle.low, p_ref, inp.leverage)
                width = max(width, line - low_p)
            width = ceil_width(max(width, EPS))
            channel = make_channel(anchor_ts, anchor_level, width, slope, inp)
            fixed = 'upper'
        else:
            anchor_level = old.lower_at(anchor_ts, tf_ns)
            width = 0.0
            for candle in window:
                x = (candle.open_ns - anchor_ts) / tf_ns
                line = anchor_level + slope * x
                high_p = pnl.pnl_price(candle.high, p_ref, inp.leverage)
                width = max(width, high_p - line)
            width = ceil_width(max(width, EPS))
            channel = make_channel(
                anchor_ts, anchor_level + width, width, slope, inp)
            fixed = 'lower'

        expand_until = int(
            confirm_ts + tf_ns
            + const.BUILD_WIDTH_TIME_FACTOR * (confirm_ts - b0_ts))
        candidate = replace(
            channel,
            confirm_at_ns=confirm_ts,
            expand_until_ns=expand_until,
            fixed_side=fixed,
            width_limit=max(float(width), max_width),
            breakout_at_ns=b0_ts,
            breakout_level=b0_level,
            breakout_direction=direction,
            breakout_confirm_at_ns=confirm_ts,
            breakout_anchor_at_ns=anchor_ts,
            breakout_anchor_level=anchor_level,
        )
        if _regression_pinned_fit(
                candidate, candles, p_ref, inp.leverage, tf_ns):
            return candidate
    return None



def _try_regression_breakout(inp: RecalcInput, channel: Channel,
                             candles: list[Candle], p_ref: float, tf_ns: int,
                             event: dict,
                             base: Optional[Channel] = None) -> RecalcResult:
    base_channel = base or channel
    close_id = (
        base.id if (base is not None
                    and base.state == const.STATE_BUILDING
                    and base.id) else None)
    candidate = build_from_regression_breakout(
        inp, candles, p_ref, tf_ns, event, base=base_channel)
    reason: Optional[str] = 'build_failed'
    diag: dict = {}
    if candidate is not None:
        accepted, reason, diag = accept_channel(
            inp, candidate, candles, p_ref, tf_ns, allow_shift=False)
        if accepted is not None:
            accepted = replace(
                accepted, breakout_at_ns=0, breakout_level=0.0,
                breakout_direction='', breakout_confirm_at_ns=0,
                breakout_anchor_at_ns=0, breakout_anchor_level=0.0)
            state = state_for(inp, accepted, candles, p_ref, tf_ns)
            return _result(
                inp, const.ACTION_NEW_CHANNEL, state['status'], None,
                channel=accepted,
                deactivate=channel.id,
                parameters=state['parameters'],
                diagnostics=state['diagnostics'],
                last_out_ts=event.get('out_ts'),
                closed_at_ns=accepted.opened_at_ns,
                p_ref=p_ref,
                pending_until_ns=0,
                close_channel_id=close_id,
                close_channel_at_ns=(
                    accepted.opened_at_ns if close_id else None),
                breakout=_breakout_payload(event, candidate))

    state = state_for(inp, channel, candles, p_ref, tf_ns)
    if diag:
        state['diagnostics'].update(diag)
    building = (replace(candidate, state=const.STATE_BUILDING)
                if candidate is not None else None)
    close_at = None
    if close_id:
        close_at = (int(candidate.opened_at_ns) if candidate is not None
                    else int(event['break_ts']))
    return _result(
        inp, const.ACTION_NONE, const.STATUS_BUILDING_REFUSED, reason,
        channel=building,
        parameters=state['parameters'],
        diagnostics=state['diagnostics'],
        last_out_ts=event.get('out_ts'),
        pending_until_ns=0,
        close_channel_id=close_id,
        close_channel_at_ns=close_at,
        breakout=_breakout_payload(event, candidate),
    )


def build_from_regression_old_line(inp: RecalcInput, old: Channel,
                                   candles: list[Candle], p_ref: float,
                                   tf_ns: int, anchor_ns: int,
                                   mode: str, direction: str,
                                   building: Optional[Channel] = None
                                   ) -> Optional[Channel]:
    """Regression channel from the old line for stale/invalid rebuilds."""
    if mode not in ('inside', 'outside') or direction not in ('up', 'down'):
        return None
    window = _regression_window(old, candles)
    if window is None:
        return None
    if building is not None:
        anchor_ns = int(building.opened_at_ns)
        slope = float(building.slope)
        width = float(building.width)
    else:
        anchor_ns = max(int(anchor_ns), int(old.opened_at_ns))
        slope = _regression_slope_window(window, p_ref, inp.leverage)
        width = 0.0
    boundary = (old.upper_at(anchor_ns, tf_ns) if direction == 'up'
                else old.lower_at(anchor_ns, tf_ns))
    for candle in window:
        x = (candle.open_ns - anchor_ns) / tf_ns
        line = boundary + slope * x
        high_p = pnl.pnl_price(candle.high, p_ref, inp.leverage)
        low_p = pnl.pnl_price(candle.low, p_ref, inp.leverage)
        if direction == 'up':
            width = max(width, (high_p - line) if mode == 'outside'
                        else (line - low_p))
        else:
            width = max(width, (line - low_p) if mode == 'outside'
                        else (high_p - line))
    max_width = const.MAX_BUILD_WIDTH_FACTOR * max(float(old.width), EPS)
    width = ceil_width(max(width, EPS))
    if direction == 'up':
        upper = boundary + width if mode == 'outside' else boundary
    else:
        upper = boundary if mode == 'outside' else boundary + width
    channel = make_channel(anchor_ns, upper, width, slope, inp)
    fixed = ('lower' if direction == 'up' and mode == 'outside'
             else 'upper' if direction == 'up'
             else 'upper' if mode == 'outside' else 'lower')
    confirm_ts = int(candles[-1].open_ns)
    expand_until = int(
        confirm_ts + tf_ns
        + const.BUILD_WIDTH_TIME_FACTOR * (confirm_ts - anchor_ns))
    return replace(channel, confirm_at_ns=confirm_ts,
                   expand_until_ns=expand_until, fixed_side=fixed,
                   width_limit=max(float(width), max_width))


def _rebuild_stale_regression(inp: RecalcInput, channel: Channel,
                              candles: list[Candle], p_ref: float,
                              tf_ns: int) -> RecalcResult:
    anchor_ns, mode, direction = _rebuild_event(
        inp, channel, candles, p_ref, tf_ns, stale=True)
    building = _anchored_building(inp, channel, tf_ns, mode, direction)
    if building is not None:
        anchor_ns = int(building.opened_at_ns)
    candidate = build_from_regression_old_line(
        inp, channel, candles, p_ref, tf_ns,
        anchor_ns, mode, direction, building)
    if candidate is None:
        return _result(
            inp, const.ACTION_NONE, const.STATUS_INSUFFICIENT_DATA,
            'stale_no_candidate', pending_until_ns=0)
    accepted, reason, diag = accept_channel(
        inp, candidate, candles, p_ref, tf_ns, allow_shift=False)
    if accepted is not None:
        state = state_for(inp, accepted, candles, p_ref, tf_ns)
        return _result(
            inp, const.ACTION_REBUILD, state['status'], 'stale_rebuild',
            channel=accepted,
            deactivate=channel.id,
            parameters=state['parameters'],
            diagnostics=state['diagnostics'],
            closed_at_ns=accepted.opened_at_ns,
            p_ref=p_ref)
    state = state_for(inp, channel, candles, p_ref, tf_ns)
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


def _rebuild_invalid_regression(inp: RecalcInput, channel: Channel,
                                candles: list[Candle], p_ref: float,
                                tf_ns: int, state: dict) -> RecalcResult:
    anchor_ns, mode, direction = _rebuild_event(
        inp, channel, candles, p_ref, tf_ns, stale=False)
    building = _anchored_building(inp, channel, tf_ns, mode, direction)
    if building is not None:
        anchor_ns = int(building.opened_at_ns)
    candidate = build_from_regression_old_line(
        inp, channel, candles, p_ref, tf_ns,
        anchor_ns, mode, direction, building)
    building_out: Optional[Channel] = None
    if candidate is not None:
        accepted, reason, diag = accept_channel(
            inp, candidate, candles, p_ref, tf_ns, allow_shift=False)
        if accepted is not None:
            rebuilt = state_for(inp, accepted, candles, p_ref, tf_ns)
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


def _advance_regression(inp: RecalcInput, closed: list[Candle],
                        raw: list[Candle], tf_ns: int) -> RecalcResult:
    p_ref = float(inp.p_ref or 0.0)
    if p_ref <= 0.0:
        return _result(inp, const.ACTION_NONE,
                       const.STATUS_INSUFFICIENT_DATA,
                       'invalid normalization reference price')
    channel = inp.channel
    assert channel is not None
    data = raw or closed

    stale = _is_stale(channel, data, p_ref, inp.leverage, tf_ns,
                      int(inp.stale_candles or 0))
    active_state = state_for(inp, channel, data, p_ref, tf_ns)

    building = max(
        (c for c in inp.chain
         if c is not None and c.state == const.STATE_BUILDING
         and c.closed_at_ns is None),
        key=lambda c: int(c.opened_at_ns), default=None)

    # B must be processed before building expansion, stale and invalid:
    # invalid/rebuild is the last resort and must not replace a live B point.
    event = detect_regression_breakout(
        inp, data, p_ref, tf_ns, channel=channel)
    old_break_ts = int(channel.breakout_at_ns or 0)
    old_direction = channel.breakout_direction or ''
    new_break_ts = int(event['break_ts'] or 0)
    new_direction = event['direction'] or ''
    b_changed = (
        new_break_ts != old_break_ts
        or new_direction != old_direction
        or (event['confirmed'] and
            int(event['confirm_ts'] or 0)
            != int(channel.breakout_confirm_at_ns or 0)))
    b_cancelled = bool(old_break_ts) and (
        not new_break_ts
        or new_break_ts != old_break_ts
        or new_direction != old_direction)

    drop_building_id: Optional[int] = None
    if b_cancelled and building is not None:
        if (building.breakout_at_ns == old_break_ts
                or building.opened_at_ns == old_break_ts):
            drop_building_id = building.id

    # Persist a pending or confirmed B and wait for confirmation. Do not let
    # stale/invalid rebuild replace an active breakout point.
    if new_break_ts and not event['confirmed']:
        return _result(
            inp, const.ACTION_NONE, active_state['status'], None,
            parameters=active_state['parameters'],
            diagnostics=active_state['diagnostics'],
            pending_until_ns=0,
            breakout=(_breakout_payload(event, channel) if b_changed else None),
            cancel_breakout=False,
            drop_building_id=drop_building_id,
        )

    # A confirmed B with no building: create the candidate. If a building
    # already exists for this B, the normal building branch below handles it.
    if new_break_ts and event['confirmed'] and building is None:
        return _try_regression_breakout(
            inp, channel, data, p_ref, tf_ns, event)

    # If B was cancelled and there is no new B, clear it and let the candidate
    # branch handle the rest. A full return removes the associated building.
    if b_cancelled and new_break_ts == 0:
        if drop_building_id is not None:
            building = None
        # An existing candidate still blocks stale/invalid rebuild; rebuild is
        # the last resort only when neither B nor candidate remains.
        if building is not None:
            expanded = _expand_building(
                inp, channel, building, data, p_ref, tf_ns)
            if expanded is not building:
                return _result(
                    inp, const.ACTION_NONE, active_state['status'],
                    'building expanded', channel=expanded,
                    parameters=active_state['parameters'],
                    diagnostics=active_state['diagnostics'],
                    pending_until_ns=0,
                    cancel_breakout=True,
                    drop_building_id=drop_building_id,
                )
            return _result(
                inp, const.ACTION_NONE, active_state['status'], None,
                parameters=active_state['parameters'],
                diagnostics=active_state['diagnostics'],
                pending_until_ns=0,
                cancel_breakout=True,
                drop_building_id=drop_building_id,
            )
        if stale:
            result = _rebuild_stale_regression(
                inp, channel, data, p_ref, tf_ns)
            return replace(
                result, cancel_breakout=True,
                drop_building_id=drop_building_id)
        if not active_state['valid']:
            result = _rebuild_invalid_regression(
                inp, channel, data, p_ref, tf_ns, active_state)
            return replace(
                result, cancel_breakout=True,
                drop_building_id=drop_building_id)
        return _result(
            inp, const.ACTION_NONE, active_state['status'], None,
            parameters=active_state['parameters'],
            diagnostics=active_state['diagnostics'],
            pending_until_ns=0,
            cancel_breakout=True,
            drop_building_id=drop_building_id,
        )

    # A new B replacing an old B: remove the old candidate, then use the normal
    # building branch or create the new candidate.
    if b_changed and new_break_ts:
        building = None if drop_building_id is not None else building

    if building is not None:
        expanded = _expand_building(
            inp, channel, building, data, p_ref, tf_ns)
        building_event = detect_regression_breakout(
            inp, data, p_ref, tf_ns, channel=expanded)
        if (building_event['confirmed']
                and building_event['out_ts'] != inp.last_out_ts):
            return _try_regression_breakout(
                inp, channel, data, p_ref, tf_ns, building_event,
                base=expanded)
        if expanded is not building:
            return _result(
                inp, const.ACTION_NONE, active_state['status'],
                'building expanded', channel=expanded,
                parameters=active_state['parameters'],
                diagnostics=active_state['diagnostics'],
                pending_until_ns=0,
                breakout=(_breakout_payload(event, channel) if b_changed else None),
                drop_building_id=drop_building_id,
            )

    if b_changed and new_break_ts and event['confirmed']:
        result = _try_regression_breakout(
            inp, channel, data, p_ref, tf_ns, event)
        if drop_building_id is not None:
            result = replace(result, drop_building_id=drop_building_id)
        return result

    if building is None and stale:
        return _rebuild_stale_regression(
            inp, channel, data, p_ref, tf_ns)

    if building is None and not active_state['valid']:
        return _rebuild_invalid_regression(
            inp, channel, data, p_ref, tf_ns, active_state)

    return _result(inp, const.ACTION_NONE, active_state['status'], None,
                   parameters=active_state['parameters'],
                   diagnostics=active_state['diagnostics'],
                   pending_until_ns=0,
                   breakout=(_breakout_payload(event, channel) if b_changed else None),
                   drop_building_id=drop_building_id)



# ----------------------------------------------------------------------
# Acceptance: geometry and raw-target validity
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
        stats.upper, stats.lower, fitted.slope, fitted.drawdown,
        inp.beta_tf)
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
    """One recalculation (В§3.12 of plan v11)."""
    if inp.tf_seconds <= 0:
        return _result(inp, const.ACTION_NONE,
                       const.STATUS_UNSUPPORTED_TIMEFRAME,
                       'timeframe_seconds <= 0')

    tf_ns = inp.tf_seconds * 1_000_000_000
    raw = sorted(inp.candles, key=lambda c: c.open_ns)
    closed = closed_candles(raw, inp.now_ns, inp.tf_seconds)
    if not closed:
        return _result(inp, const.ACTION_NONE,
                       const.STATUS_INSUFFICIENT_DATA, 'no closed candles')

    if inp.channel is None or inp.p_ref is None:
        return _bootstrap(inp, closed, tf_ns)

    if inp.channel_type == const.CHANNEL_TYPE_REGRESSION:
        return _advance_regression(inp, closed, raw, tf_ns)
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


def _build_width_cap(inp: RecalcInput, old: Channel, building: Channel,
                     closed: list[Candle], p_ref: float,
                     tf_ns: int) -> float:
    """Width cap for building expansion from current stats."""
    stats = _overlaps(inp, building, closed, p_ref, tf_ns)
    stats_sum = stats.upper + stats.lower
    if stats_sum > 0.0:
        return const.MAX_BUILD_WIDTH_RAW_FACTOR * stats_sum
    return const.MAX_BUILD_WIDTH_FACTOR * max(float(old.width), EPS)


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
        if inp.channel_type == const.CHANNEL_TYPE_REGRESSION:
            return building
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

    cap = _build_width_cap(
        inp, old, building, closed, p_ref, tf_ns)
    width = min(ceil_width(max(width, EPS)), ceil_width(cap))
    if width <= building.width + EPS:
        return building

    upper = fixed0 + width if fixed_side == 'lower' else fixed0
    expanded = make_channel(building.opened_at_ns, upper, width, slope, inp)
    return replace(expanded, state=const.STATE_BUILDING,
                   confirm_at_ns=building.confirm_at_ns,
                   expand_until_ns=building.expand_until_ns,
                   fixed_side=building.fixed_side,
                   width_limit=building.width_limit,
                   breakout_at_ns=building.breakout_at_ns,
                   breakout_level=building.breakout_level,
                   breakout_direction=building.breakout_direction,
                   breakout_confirm_at_ns=building.breakout_confirm_at_ns,
                   breakout_anchor_at_ns=building.breakout_anchor_at_ns,
                   breakout_anchor_level=building.breakout_anchor_level)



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
         if c is not None and c.state == const.STATE_BUILDING
         and c.closed_at_ns is None),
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
    close_id = (
        base.id if (base is not None
                    and base.state == const.STATE_BUILDING
                    and base.id) else None)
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
                pending_until_ns=0,
                close_channel_id=close_id,
                close_channel_at_ns=(
                    accepted.opened_at_ns if close_id else None))

    state = state_for(inp, channel, closed, p_ref, tf_ns)
    if diag:
        state['diagnostics'].update(diag)
    building = (replace(candidate, state=const.STATE_BUILDING)
                if candidate is not None else None)

    close_at = None
    if close_id:
        if candidate is not None:
            close_at = int(candidate.opened_at_ns)
        else:
            start = (breakout['break_idx']
                     + const.BREAKOUT_FIRST_POINT_OFFSET)
            close_at = int(
                closed[max(start, 0)].open_ns
                if breakout['break_idx'] < len(closed) else 0)

    pending_until = 0
    last_out_ts = int(breakout['out_ts'])

    return _result(
        inp, const.ACTION_NONE, const.STATUS_BUILDING_REFUSED, reason,
        channel=building,
        parameters=state['parameters'],
        diagnostics=state['diagnostics'],
        last_out_ts=last_out_ts,
        pending_until_ns=pending_until,
        close_channel_id=close_id,
        close_channel_at_ns=close_at)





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
        if candidate.closed_at_ns is not None:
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


