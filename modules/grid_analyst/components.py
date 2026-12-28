# modules/grid_analyst/components.py
# Copyright (c) 2026 sergson (https://github.com/sergson)
# Licensed under GNU General Public License v3.0
# DISCLAIMER: Trading cryptocurrencies involves significant risk.
# This software is for educational purposes only. Use at your own risk.
# v 0.6.0.1

"""UI grid_analyst: form, card, chart, callbacks.

Style follows the other bots: `core.graphics` (Plotly factories and info_panel),
`core.styles` (compact fields and card), `core.colors` (palette).
No calculations here: values are read from the analyst DB and the config.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import os

import pandas as pd
import plotly.graph_objects as go
from dash import (ALL, MATCH, Input, Output, State, callback_context, dcc,
                  html, no_update)

from core import auto_reg, colors, graphics, styles
from core import styles as ui_compact
from core.database import DBSQLite3, get_all_bots, get_bot_config
from core.logger import perf_logger
from core.styles import dropdown_field, input_field

from .lib import const, pnl

logger = perf_logger.get_logger("grid_analyst_ui", "analytics")

FIELD_PREFIX = "grid_analyst-field"
GRAPH_TYPE = "analyst-graph"
PANEL_TYPE = "analyst-panel"
HEADER_TYPE = "analyst-bot-header"


# ----------------------------------------------------------------------
# Form
# ----------------------------------------------------------------------
def form_component(current_bot_id=None):
    all_bots = get_all_bots()
    collector_options = [
        {"label": f"{b['name']} (ID {b['id']})", "value": b["id"]}
        for b in all_bots if b["type"] == "collector"
    ] or [{"label": "None", "value": None}]

    source_options = [{"label": "None", "value": None}]
    for b in all_bots:
        if b.get("type") != "grid_analyst":
            continue
        if str(b.get("id")) == str(current_bot_id):
            continue
        source_options.append({
            "label": f"{b['name']} (ID {b['id']})",
            "value": b["id"],
        })

    collector_bot_id = None
    leverage = const.DEFAULT_LEVERAGE
    strategy = const.DEFAULT_STRATEGY
    max_count = const.DEFAULT_MAX_COUNT
    breakeven = const.DEFAULT_BREAKEVEN
    beta_tf = const.DEFAULT_BETA_TF
    channel_type = const.DEFAULT_CHANNEL_TYPE
    edge_dead_zone = const.DEFAULT_EDGE_DEAD_ZONE
    long_zone_upper = const.DEFAULT_LONG_ZONE_UPPER
    short_zone_lower = const.DEFAULT_SHORT_ZONE_LOWER
    source_bot_id = None
    logic_long = const.DEFAULT_SOURCE_LOGIC
    logic_short = const.DEFAULT_SOURCE_LOGIC

    editing = current_bot_id is not None
    config = {}
    if editing:
        config = get_bot_config(current_bot_id) or {}
        collector_bot_id = config.get('collector_bot_id', collector_bot_id)
        leverage = config.get('leverage', leverage)
        strategy = config.get('averaging_strategy', strategy)
        max_count = config.get('max_averaging_count', max_count)
        breakeven = config.get('breakeven_pnl', breakeven)
        beta_tf = config.get('beta_tf', beta_tf)
        channel_type = config.get('channel_type', channel_type)
        edge_dead_zone = config.get('edge_dead_zone', edge_dead_zone)
        long_zone_upper = config.get('long_zone_upper', long_zone_upper)
        short_zone_lower = config.get('short_zone_lower', short_zone_lower)
        source_bot_id = config.get('side_source_bot_id', source_bot_id)
        logic_long = config.get('side_logic_long', logic_long)
        logic_short = config.get('side_logic_short', logic_short)

    timeframe = config.get('timeframe')
    timeframe_line = html.Div(
        f"Timeframe: {timeframe} (inherited from collector)"
        if timeframe else
        "Timeframe: inherited from collector on the first recalculation",
        style=ui_compact.HELP_STYLE,
    )

    return html.Div([
        dropdown_field(
            {"type": FIELD_PREFIX, "field": "collector_bot_id"},
            "Collector Bot",
            options=collector_options,
            value=collector_bot_id,
            disabled=editing,
            inline=True,
            help_text="Candles and market info source",
        ),
        input_field(
            {"type": FIELD_PREFIX, "field": "max_averaging_count"},
            "Max Averaging Count",
            type="number", value=max_count, min=1, max=500, step=1, inline=True,
        ),
        dropdown_field(
            {"type": FIELD_PREFIX, "field": "channel_type"},
            "Channel Type",
            options=[
                {"label": "ZigZag", "value": const.CHANNEL_TYPE_ZIGZAG},
                {"label": "Regression", "value": const.CHANNEL_TYPE_REGRESSION},
            ],
            value=channel_type, inline=True,
            help_text="Breakout channel construction mode",
        ),
        dropdown_field(
            {"type": FIELD_PREFIX, "field": "averaging_strategy"},
            "Averaging Strategy",
            options=[
                {"label": "Equal volumes [1,1,1,...]", "value": "equal"},
                {"label": "Sum previous [1,2,4,8,...]", "value": "sum_prev"},
                {"label": "Double [2,4,8,16,...]", "value": "double"},
                {"label": "Triple [1,3,9,27,...]", "value": "triple"},
            ],
            value=strategy, inline=True,
        ),
        input_field(
            {"type": FIELD_PREFIX, "field": "leverage"},
            "Leverage",
            type="number", value=leverage, min=1, max=500, step=1, inline=True,
        ),
        input_field(
            {"type": FIELD_PREFIX, "field": "breakeven_pnl"},
            "Breakeven PNL (%)",
            type="number", value=breakeven, min=0, step=0.01, inline=True,
            help_text="Minimum acceptable target; also the grid hysteresis",
        ),
        input_field(
            {"type": FIELD_PREFIX, "field": "beta_tf"},
            "Impact of slope over time in TFs",
            type="number", value=beta_tf, min=0, max=10, step=0.1,
            inline=True,
            help_text="Multiplier for the channel slope in side targets (β_tf)",
        ),
        input_field(
            {"type": FIELD_PREFIX, "field": "edge_dead_zone"},
            "Edge dead zone",
            type="number", value=edge_dead_zone, min=0, max=0.4, step=0.01,
            inline=True,
            help_text="Dead zone at both edges, share of channel width (0..0.4)",
        ),
        input_field(
            {"type": FIELD_PREFIX, "field": "long_zone_upper"},
            "Long zone upper",
            type="number", value=long_zone_upper, min=0, max=0.7, step=0.01,
            inline=True,
            help_text="Long is allowed up to this price position (0..0.7)",
        ),
        input_field(
            {"type": FIELD_PREFIX, "field": "short_zone_lower"},
            "Short zone lower",
            type="number", value=short_zone_lower, min=0.3, max=1, step=0.01,
            inline=True,
            help_text="Short is allowed above this price position (0.3..1)",
        ),
        dropdown_field(
            {"type": FIELD_PREFIX, "field": "side_source_bot_id"},
            "Side source analyst",
            options=source_options,
            value=source_bot_id,
            inline=True,
            help_text="Another analyst whose final side availability is used",
        ),
        dropdown_field(
            {"type": FIELD_PREFIX, "field": "side_logic_long"},
            "Long logic",
            options=[
                {"label": "AND", "value": const.LOGIC_AND},
                {"label": "OR", "value": const.LOGIC_OR},
                {"label": "NOT (source)", "value": const.LOGIC_NOT},
                {"label": "XOR", "value": const.LOGIC_XOR},
            ],
            value=logic_long, inline=True,
        ),
        dropdown_field(
            {"type": FIELD_PREFIX, "field": "side_logic_short"},
            "Short logic",
            options=[
                {"label": "AND", "value": const.LOGIC_AND},
                {"label": "OR", "value": const.LOGIC_OR},
                {"label": "NOT (source)", "value": const.LOGIC_NOT},
                {"label": "XOR", "value": const.LOGIC_XOR},
            ],
            value=logic_short, inline=True,
        ),
        timeframe_line,
    ], style=ui_compact.STYLE_FORM)


# ----------------------------------------------------------------------
# Configuration normalization
# ----------------------------------------------------------------------
def _to_float(value, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return float(default)


def _to_int(value, default: int) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return int(default)


def prepare_config_for_save(raw_config: dict) -> dict:
    """Type and range coercion before saving."""
    config = raw_config.copy()

    config['leverage'] = min(
        max(_to_float(config.get('leverage'), const.DEFAULT_LEVERAGE), 1.0),
        500.0)
    config['max_averaging_count'] = min(
        max(_to_int(config.get('max_averaging_count'),
                    const.DEFAULT_MAX_COUNT), 1),
        500)
    config['breakeven_pnl'] = max(
        _to_float(config.get('breakeven_pnl'), const.DEFAULT_BREAKEVEN), 0.0)
    config['beta_tf'] = min(max(
        _to_float(config.get('beta_tf'), const.DEFAULT_BETA_TF), 0.0), 10.0)
    config['edge_dead_zone'] = min(max(
        _to_float(config.get('edge_dead_zone'),
                  const.DEFAULT_EDGE_DEAD_ZONE), 0.0), 0.4)
    config['long_zone_upper'] = min(max(
        _to_float(config.get('long_zone_upper'),
                  const.DEFAULT_LONG_ZONE_UPPER), 0.0), 0.7)
    config['short_zone_lower'] = min(max(
        _to_float(config.get('short_zone_lower'),
                  const.DEFAULT_SHORT_ZONE_LOWER), 0.3), 1.0)

    raw_source = config.get('side_source_bot_id')
    if raw_source in (None, '', 'None'):
        config['side_source_bot_id'] = None
    else:
        try:
            source_id = int(float(raw_source))
            config['side_source_bot_id'] = source_id if source_id > 0 else None
        except (TypeError, ValueError):
            config['side_source_bot_id'] = None
    if config.get('side_logic_long') not in const.LOGIC_OPS:
        config['side_logic_long'] = const.LOGIC_AND
    if config.get('side_logic_short') not in const.LOGIC_OPS:
        config['side_logic_short'] = const.LOGIC_AND

    strategy = config.get('averaging_strategy')
    if strategy not in const.STRATEGIES:
        config['averaging_strategy'] = const.DEFAULT_STRATEGY
    if config.get('channel_type') not in const.CHANNEL_TYPES:
        config['channel_type'] = const.DEFAULT_CHANNEL_TYPE

    config.pop('bot_type', None)
    return config


# ----------------------------------------------------------------------
# Read snapshot from the analyst DB (own DB, not someone else's)
# ----------------------------------------------------------------------
def read_snapshot(bot_id: int, config: dict) -> dict:
    empty = {'channels': [], 'sides': {}, 'prices': []}
    db_path = config.get('data_db_path') or f"data/bot_{bot_id}.db"
    if not os.path.exists(db_path):
        return empty

    env = DBSQLite3(db_path)
    try:
        channels = env['analyst.channels'].search(
            [], order='opened_at_ns ASC').read()
        parameters = env['analyst.parameters'].search([]).read()
        prices = env['analyst.prices'].search(
            [], order='timestamp DESC', limit=500).read()
    except Exception as e:
        logger.debug(f"analyst snapshot #{bot_id}: {e}")
        return empty
    finally:
        try:
            env.close()
        except Exception:
            pass

    sides = {row.get('side'): row for row in parameters}
    prices.sort(key=lambda r: int(r.get('timestamp') or 0))
    return {'channels': channels, 'sides': sides, 'prices': prices}


def _fmt(value, digits: int = 2) -> str:
    if value is None:
        return '—'
    try:
        return f"{float(value):.{digits}f}"
    except (TypeError, ValueError):
        return str(value)


def _active_channel(channels: list, generation: int):
    current = [c for c in channels
               if int(c.get('normalization_generation') or 0) == generation]
    active = [c for c in current if c.get('state') == const.STATE_ACTIVE]
    return (active[-1] if active else None), current


# ----------------------------------------------------------------------
# Values panel
# ----------------------------------------------------------------------
def _channel_position(channel: dict, pnl_value, ts_ns: int,
                      tf_ns: int):
    """Price position and centrality in a given channel (for the panel)."""
    if not channel or pnl_value is None or not tf_ns:
        return None, None
    try:
        width = float(channel.get('channel_width') or 0.0)
        opened = int(channel.get('opened_at_ns') or 0)
        upper0 = float(channel.get('upper_at_open') or 0.0)
        slope = float(channel.get('channel_slope') or 0.0)
        pnl_value = float(pnl_value)
    except (TypeError, ValueError):
        return None, None
    if width <= 0.0:
        return None, None
    upper = upper0 + slope * ((ts_ns - opened) / tf_ns)
    lower = upper - width
    p = max(0.0, min(1.0, (pnl_value - lower) / width))
    return p, 1.0 - (2.0 * abs(p - 0.5)) ** 2


def _time_text(ts_ns) -> str:
    try:
        return pd.to_datetime(int(ts_ns), unit='ns', utc=True).strftime(
            '%m-%d %H:%M')
    except (TypeError, ValueError):
        return '—'


def _render_panel(bot_id: int, config: dict):
    snapshot = read_snapshot(bot_id, config)
    generation = int(config.get('_normalization_generation') or 0)
    active, current = _active_channel(snapshot['channels'], generation)
    active_list = [c for c in current if c.get('state') == const.STATE_ACTIVE]
    previous_list = [c for c in current if c.get('state') == const.STATE_PREVIOUS]
    building_list = [c for c in current if c.get('state') == const.STATE_BUILDING]
    candidate_checks = config.get('_candidate_checks') or {}
    if not isinstance(candidate_checks, dict):
        candidate_checks = {}
    try:
        candidate_id = int(candidate_checks.get('candidate_id') or 0)
    except (TypeError, ValueError):
        candidate_id = 0
    building = next(
        (c for c in building_list
         if str(c.get('id')) == str(candidate_id)),
        None,
    ) if candidate_id else None
    gen_line = (f"{generation} | "
                f"active {len(active_list)}, "
                f"previous {len(previous_list)}, "
                f"building {len(building_list)}")
    long_row = snapshot['sides'].get('long') or {}
    short_row = snapshot['sides'].get('short') or {}
    values = (long_row if long_row.get('upper_overlap') is not None
              else short_row)

    status = config.get('_last_status')
    reason = config.get('_last_reason')
    status_text = const.STATUS_LABELS.get(status, status or '—')
    if reason:
        status_text = f"{status_text} ({reason})"

    flags = []
    if values.get('low_sample'):
        flags.append(html.Span("⚠ low data",
                               style={'color': colors.ORANGE,
                                      'fontWeight': 'bold'}))
    if status == const.STATUS_CHANNEL_INVALID:
        flags.append(html.Span("channel invalid",
                               style={'color': colors.DARK_RED,
                                      'fontWeight': 'bold'}))
    if values.get('stale'):
        flags.append(html.Span("stale", style={'color': colors.DARK_RED}))

    a = active or {}
    b = building or {}
    v = values

    def pick(field):
        """Active channel geometry; fallback — parameters."""
        val = a.get(field)
        return val if val is not None else v.get(field)

    def section(title, color):
        return ("", html.Div(title, style={
            'fontWeight': 'bold',
            'color': color,
            'fontSize': styles.FONT_SIZE_COMPACT,
            'marginTop': '5px',
            'marginBottom': '1px',
        }))

    zone_d = float(config.get('edge_dead_zone',
                              const.DEFAULT_EDGE_DEAD_ZONE))
    zone_l = float(config.get('long_zone_upper',
                              const.DEFAULT_LONG_ZONE_UPPER))
    zone_s = float(config.get('short_zone_lower',
                              const.DEFAULT_SHORT_ZONE_LOWER))
    source_diag = config.get('_side_source_diag') or {}
    if not isinstance(source_diag, dict):
        source_diag = {}
    long_diag = source_diag.get('long') or {}
    short_diag = source_diag.get('short') or {}
    n = int(config.get('max_averaging_count') or 0)
    strategy = config.get('averaging_strategy') or '—'

    prices = snapshot.get('prices') or []
    last = prices[-1] if prices else {}
    last_ts = int(last.get('timestamp') or 0)
    last_pnl = last.get('pnl')
    tf_ns = int(config.get('timeframe_seconds') or 0) * 1_000_000_000
    bp, bc = _channel_position(b, last_pnl, last_ts, tf_ns)
    ap = v.get('price_position')
    ac = v.get('centrality')
    if ap is None and a:
        ap, ac = _channel_position(a, last_pnl, last_ts, tf_ns)

    active_id = a.get('id')
    active_valid = bool(a.get('valid')) if a else None
    active_title = (f"ACTIVE CHANNEL #{active_id}"
                    if active else "ACTIVE CHANNEL — none")

    rows = [
        # --- Configuration ---
        ("Collector", f"#{config.get('collector_bot_id')} | "
                      f"TF {config.get('timeframe') or '—'}"),
        ("State", status_text),
        ("Generation", gen_line),
        ("Leverage, L", _fmt(config.get('leverage'), 0)),
        ("Max averaging count, n", str(n)),
        ("Strategy", strategy),
        ("Channel type", config.get('channel_type')
                        or const.DEFAULT_CHANNEL_TYPE),
        ("Breakeven, B", _fmt(config.get('breakeven_pnl'))),
        ("Impact of slope over time in TFs",
         _fmt(config.get('beta_tf', const.DEFAULT_BETA_TF))),
        ("Edge dead zone", f"{_fmt(zone_d, 2)} .. {_fmt(1.0 - zone_d, 2)}"),
        ("Long zone", f"{_fmt(zone_d, 2)} .. {_fmt(zone_l, 2)}"),
        ("Short zone", f"{_fmt(zone_s, 2)} .. {_fmt(1.0 - zone_d, 2)}"),
        ("Side source", f"#{config.get('side_source_bot_id')}"
                        if config.get('side_source_bot_id') else "—"),
        ("Reference price, p_ref",
         _fmt(config.get('_norm_reference_price'), 6)),

        # --- Active channel ---
        section(active_title,
                colors.DARK_BLUE if active_valid else colors.DARK_RED),
        ("Parameters for channel", f"#{v.get('channel_id') or '—'}"),
        ("Active flag (DB)",
         ('—' if active_valid is None else str(active_valid))),
        ("Active channel valid (R_max > B)",
         str(bool(v.get('channel_valid')))),
        ("Channel width, W", _fmt(pick('channel_width'))),
        ("Grid step, A = W/(n+1)", _fmt(pick('grid_step'))),
        ("Pos. avg, PA=A·Σ(i·v_i)/Σ(v_i)", _fmt(pick('pos_avg'))),
        ("Drawdown, D=A·n−PA", _fmt(pick('strategy_drawdown'))),
        ("Liquidation, Q=W-D", _fmt(pick('liquidation_level'))),
        ("Channel slope, β", _fmt(pick('channel_slope'), 4)),
        ("Price pos., p", _fmt(ap, 3)),
        ("Centrality, c", _fmt(ac, 3)),
        ("Up. overlap, O_up", _fmt(v.get('upper_overlap'))),
        ("Low. overlap, O_down", _fmt(v.get('lower_overlap'))),
        ("Long targ., T_l",
         f"{_fmt(long_row.get('side_target'))} | "
         f"final allowed={bool(long_row.get('allowed'))}"),
        ("Long own", f"allowed={bool(long_diag.get('own_allowed', long_row.get('allowed')))}"
                     f" | {long_diag.get('own_deny_reason') or '—'}"),
        ("Long source", f"{const.SOURCE_STATUS_LABELS.get(long_diag.get('source_status') or const.SOURCE_STATUS_NONE, const.SOURCE_STATUS_NONE)}"
                        f" | allowed={bool(long_diag.get('source_allowed'))}"),
        ("Long logic", long_diag.get('source_logic')
                       or config.get('side_logic_long')
                       or const.DEFAULT_SOURCE_LOGIC),
        ("Long deny reason", long_row.get('deny_reason') or '—'),
        ("Short targ., T_s",
         f"{_fmt(short_row.get('side_target'))} | "
         f"final allowed={bool(short_row.get('allowed'))}"),
        ("Short own", f"allowed={bool(short_diag.get('own_allowed', short_row.get('allowed')))}"
                      f" | {short_diag.get('own_deny_reason') or '—'}"),
        ("Short source", f"{const.SOURCE_STATUS_LABELS.get(short_diag.get('source_status') or const.SOURCE_STATUS_NONE, const.SOURCE_STATUS_NONE)}"
                        f" | allowed={bool(short_diag.get('source_allowed'))}"),
        ("Short logic", short_diag.get('source_logic')
                        or config.get('side_logic_short')
                        or const.DEFAULT_SOURCE_LOGIC),
        ("Short deny reason", short_row.get('deny_reason') or '—'),
        ("Raw long, R_l (c=1)", _fmt(v.get('raw_target_long'))),
        ("Raw short, R_s (c=1)", _fmt(v.get('raw_target_short'))),
        ("", html.Div(flags) if flags else None),
    ]

    if building:
        rows += [
            section(f"BUILDING CANDIDATE #{building.get('id')}",
                    colors.ORANGE),
            ("Opened", _time_text(b.get('opened_at_ns'))),
            ("Candidate valid flag (DB)", str(bool(b.get('valid')))),
            ("Reject reason", b.get('invalid_reason') or '—'),
            ("Channel width, W", _fmt(b.get('channel_width'))),
            ("Grid step, A = W/(n+1)", _fmt(b.get('grid_step'))),
            ("Pos. avg, PA", _fmt(b.get('pos_avg'))),
            ("Drawdown, D=A·n−PA", _fmt(b.get('strategy_drawdown'))),
            ("Liquidation, Q=W-D", _fmt(b.get('liquidation_level'))),
            ("Channel slope, β", _fmt(b.get('channel_slope'), 4)),
            ("Price pos., p", _fmt(bp, 3)),
            ("Centrality, c", _fmt(bc, 3)),
            ("Up. overlap", _fmt(candidate_checks.get('upper_overlap'))),
            ("Low. overlap", _fmt(candidate_checks.get('lower_overlap'))),
            ("Raw long", _fmt(candidate_checks.get('raw_target_long'))),
            ("Raw short", _fmt(candidate_checks.get('raw_target_short'))),
        ]

    return graphics.info_panel(rows)


# ----------------------------------------------------------------------
# Channel chart in PNL
# ----------------------------------------------------------------------
def _channel_line_y(channel: dict, ts_ns: int, tf_ns: int,
                    upper: bool) -> float:
    slope = float(channel.get('channel_slope') or 0.0)
    opened = int(channel.get('opened_at_ns') or 0)
    base = float(channel.get('upper_at_open') or 0.0)
    if not upper:
        base -= float(channel.get('channel_width') or 0.0)
    steps = (ts_ns - opened) / tf_ns if tf_ns else 0.0
    return base + slope * steps


def build_figure(bot_id: int, config: dict, relayout_store: dict) -> go.Figure:
    fig = go.Figure()
    snapshot = read_snapshot(bot_id, config)
    generation = int(config.get('_normalization_generation') or 0)
    _active, current = _active_channel(snapshot['channels'], generation)
    tf_ns = int(config.get('timeframe_seconds') or 0) * 1_000_000_000

    prices = snapshot['prices']
    last_ts = int(prices[-1]['timestamp']) if prices else 0

    # --- channels of the current generation ---
    for channel in current:
        opened = int(channel.get('opened_at_ns') or 0)
        closed = int(channel.get('closed_at_ns') or 0) or last_ts
        if not opened or not closed or closed <= opened:
            continue
        state = channel.get('state')
        if state == const.STATE_ACTIVE:
            color, width, dash, name_suffix = (
                colors.DARK_BLUE, 3, 'solid', 'active')
        elif state == const.STATE_BUILDING:
            color, width, dash, name_suffix = (
                colors.ORANGE, 2, 'dash', 'building')
        else:
            color, width, dash, name_suffix = (
                colors.GRAY, 1, 'solid', 'previous')

        x = [pd.to_datetime(opened, unit='ns', utc=True),
             pd.to_datetime(closed, unit='ns', utc=True)]
        for upper in (True, False):
            y = [_channel_line_y(channel, opened, tf_ns, upper),
                 _channel_line_y(channel, closed, tf_ns, upper)]
            trace = graphics.line_trace(
                x, y,
                f"{name_suffix} {'upper' if upper else 'lower'}",
                color=color, width=width, dash=dash,
                hovertemplate='%{y:.2f}<extra></extra>',
            )
            if state != const.STATE_ACTIVE:
                trace.showlegend = False
            fig.add_trace(trace)

    # --- PNL high / low ---
    if prices:
        x = [pd.to_datetime(int(p['timestamp']), unit='ns', utc=True)
             for p in prices]
        p_ref = float(config.get('_norm_reference_price') or 0.0)
        leverage = float(config.get('leverage') or 0.0)
        high_y = []
        low_y = []
        for p in prices:
            close_pnl = float(p.get('pnl') or 0.0)
            high = p.get('high')
            low = p.get('low')
            if p_ref > 0.0 and leverage > 0.0 and high is not None:
                high_y.append(pnl.pnl_price(float(high), p_ref, leverage))
            else:
                high_y.append(close_pnl)
            if p_ref > 0.0 and leverage > 0.0 and low is not None:
                low_y.append(pnl.pnl_price(float(low), p_ref, leverage))
            else:
                low_y.append(close_pnl)
        fig.add_trace(graphics.line_trace(
            x, high_y, 'PNL high', color=colors.DARK_BLUE, width=1,
            hovertemplate='high %{y:.2f}<extra></extra>'))
        fig.add_trace(graphics.line_trace(
            x, low_y, 'PNL low', color=colors.ORANGE, width=1,
            hovertemplate='low %{y:.2f}<extra></extra>'))

    graphics.apply_layout(fig, uirevision='analyst', compact=True)
    stored = (relayout_store or {}).get(f"{bot_id}:{GRAPH_TYPE}")
    if stored:
        try:
            fig.update_layout(**graphics.normalize_dash_relayout(stored))
        except Exception as e:
            logger.debug(f"relayout #{bot_id}: {e}")
    return fig


# ----------------------------------------------------------------------
# Bot card
# ----------------------------------------------------------------------
def render_grid_analyst_block(bot_id: int, config: dict,
                              relayout_store: dict):
    graph = dcc.Graph(
        id={"type": GRAPH_TYPE, "index": bot_id},
        figure=build_figure(bot_id, config, relayout_store),
        config={"scrollZoom": True, "displayModeBar": True},
        style={"height": "300px", "marginTop": styles.MARGIN_ZERO},
    )

    title = (f"#{bot_id} Grid Analyst  ←  Collector Bot "
             f"#{config.get('collector_bot_id')}")

    return html.Details([
        html.Summary(
            title,
            id={"type": HEADER_TYPE, "index": bot_id},
            style=styles.bot_card_header_style(config.get('status')),
        ),
        html.Div([
            html.Div(
                _render_panel(bot_id, config),
                id={"type": PANEL_TYPE, "index": bot_id},
            ),
            html.Div([
                html.Button(
                    "Stop" if config.get("status") == "running" else "Start",
                    id={"type": "status-btn", "index": bot_id}, n_clicks=0),
                html.Button("Edit", id={"type": "edit-btn", "index": bot_id},
                            n_clicks=0),
                html.Button("Reset", id={"type": "analyst-reset-btn",
                                         "index": bot_id}, n_clicks=0),
                html.Button("Delete", id={"type": "delete", "index": bot_id},
                            n_clicks=0),
            ], style=styles.STYLE_BUTTON_ROW),
            html.Hr(style={"margin": "1px 0"}),
            graph,
        ], style=styles.STYLE_BOTCARD_BODY),
    ], open=True, style=styles.STYLE_BOTCARD)


# ----------------------------------------------------------------------
# Type registration
# ----------------------------------------------------------------------
@auto_reg
class GridAnalystTypeMeta:
    _name = "grid_analyst.type"
    display_name = "Grid Analyst"
    form_component = staticmethod(form_component)
    bot_model = "grid_analyst.bot"
    render_block = staticmethod(render_grid_analyst_block)

    @staticmethod
    def prepare_new_config(raw_config: dict) -> dict:
        return prepare_config_for_save(raw_config)

    @staticmethod
    def process_edit_save(bot_id, new_fields, old_config):
        new_fields.pop('data_db_path', None)
        config = old_config.copy()
        config.update(new_fields)
        if 'data_db_path' not in config:
            config['data_db_path'] = f"data/bot_{bot_id}.db"
        return prepare_config_for_save(config)

    @staticmethod
    def register_callbacks(app, bot_manager, loop):  # noqa: ARG004
        @app.callback(
            Output({"type": PANEL_TYPE, "index": MATCH}, "children"),
            Input("global-interval", "n_intervals"),
            State({"type": PANEL_TYPE, "index": MATCH}, "id"),
        )
        def update_analyst_panel(n, panel_id):  # noqa: ARG001
            bot_id = panel_id["index"]
            config = get_bot_config(bot_id)
            if not config:
                return no_update
            return _render_panel(bot_id, config)

        @app.callback(
            Output({"type": GRAPH_TYPE, "index": MATCH}, "figure"),
            Input("global-interval", "n_intervals"),
            State({"type": GRAPH_TYPE, "index": MATCH}, "id"),
            State("relayout-store", "data"),
        )
        def update_analyst_graph(n, graph_id, relayout_store):  # noqa: ARG001
            bot_id = graph_id["index"]
            bots = get_all_bots()
            bot = next((b for b in bots if b["id"] == bot_id), None)
            if not bot or bot["status"] != "running":
                return no_update
            config = get_bot_config(bot_id)
            if not config:
                return no_update
            return build_figure(bot_id, config, relayout_store)

        @app.callback(
            Output({"type": HEADER_TYPE, "index": MATCH}, "style"),
            Input("global-interval", "n_intervals"),
            State({"type": HEADER_TYPE, "index": MATCH}, "id"),
        )
        def update_analyst_header(n, header_id):  # noqa: ARG001
            bot_id = header_id["index"]
            bots = get_all_bots()
            bot = next((b for b in bots if b["id"] == bot_id), None)
            if not bot:
                return no_update
            return styles.bot_card_header_style(bot["status"])

        @app.callback(
            Output('bots-trigger', 'data', allow_duplicate=True),
            Input({'type': 'analyst-reset-btn', 'index': ALL}, 'n_clicks'),
            [State({'type': 'analyst-reset-btn', 'index': ALL}, 'id'),
             State('bots-trigger', 'data')],
            prevent_initial_call=True,
        )
        def reset_analyst_channels(n_clicks_list, ids_list, trigger):  # noqa: ARG001
            ctx = callback_context
            if not ctx.triggered:
                return no_update
            prop_id = ctx.triggered[0]['prop_id'].split('.')[0]
            try:
                btn_id = json.loads(prop_id)
            except (TypeError, ValueError):
                return no_update
            bot_id = btn_id.get('index')

            for i, id_dict in enumerate(ids_list):
                if (id_dict.get('index') == bot_id
                        and n_clicks_list[i] and n_clicks_list[i] > 0):
                    bot = bot_manager.bots.get(bot_id)
                    if bot is None or not hasattr(bot, 'reset_channels'):
                        logger.warning(
                            f"reset: analyst #{bot_id} has no instance")
                        return no_update
                    try:
                        future = asyncio.run_coroutine_threadsafe(
                            bot.reset_channels(), loop)
                        try:
                            future.result(timeout=15)
                        except concurrent.futures.TimeoutError:
                            logger.warning(
                                f"reset analyst #{bot_id}: still running "
                                f"in background after 15s")
                    except Exception as e:
                        logger.error(
                            f"reset analyst #{bot_id} failed: {e!r}",
                            exc_info=True)
                    return no_update
            return no_update
