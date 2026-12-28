# modules/grid_analyst/lib/const.py
# Copyright (c) 2026 sergson (https://github.com/sergson)
# Licensed under GNU General Public License v3.0
# DISCLAIMER: Trading cryptocurrencies involves significant risk.
# This software is for educational purposes only. Use at your own risk.
# v 0.6.0.1

"""Constants of the grid_analyst calculation layer.

Numbers and string identifiers only: no ORM, Dash, DB or process time.
Product parameters (min_series, k_center, k_breakout) live in the bot config;
here are their defaults and all private module constants.
"""

# --- Windows ------------------------------------------------------------
W_PROV_STEPS = 15        # first-channel bootstrap window, closed candles
STATS_WINDOW = 300       # overlap statistics window (~6·τ at τ=50)
FORWARD_WINDOW = 5       # a candle is compared with the next five present ones
FETCH_LIMIT = 500        # how many candles are requested from the collector

# NEW: product stale setting; 0 — stale disabled
DEFAULT_STALE_CANDLES = 6

# NEW: reason for the limited breakout confirmation window
REASON_BREAKOUT_TIMEOUT = 'breakout_confirmation_timeout'

# Build channel expansion limits: 5 x (raw R_l + raw R_s) for expansion,
# 3 x predecessor width as fallback, 3 x (t(c1) - t(c0)) time window.
MAX_BUILD_WIDTH_FACTOR = 3
MAX_BUILD_WIDTH_RAW_FACTOR = 5
BUILD_WIDTH_TIME_FACTOR = 3

# Breakout construction offsets.
BREAKOUT_FIRST_POINT_OFFSET = -1  # first point: one candle before breakout
BREAKOUT_CONFIRM_OFFSET = 3       # confirmation is not earlier than c0 + 3
BREAKOUT_WIDTH_TAIL = 3           # width window ends at c1 + 3

# Channel construction types.
CHANNEL_TYPE_ZIGZAG = 'ZigZag'
CHANNEL_TYPE_REGRESSION = 'Regression'
CHANNEL_TYPES = (CHANNEL_TYPE_ZIGZAG, CHANNEL_TYPE_REGRESSION)
DEFAULT_CHANNEL_TYPE = CHANNEL_TYPE_ZIGZAG
REGRESSION_WINDOW_DIVISOR = 7
REGRESSION_MIN_WINDOW = 5
# Half of the initial bootstrap window. Used when the active channel is short.
REGRESSION_FALLBACK_WINDOW = max(REGRESSION_MIN_WINDOW, W_PROV_STEPS // 2)

# --- Weights ------------------------------------------------------------
RECENCY_TAU = 50         # recency constant: weight halves every 50 candles
CENTRALITY_MIN = 0.01    # below the threshold a candle is excluded from statistics
MIN_CENTRAL_CANDLES = 10 # "too little data" threshold by candles
MIN_PAIRS = 10           # "too little data" threshold by pairs

# --- Product parameters: defaults ---------------------------------------
DEFAULT_MIN_SERIES = 10          # min_series_length — candles inside the channel
DEFAULT_CENTER_SHIFT = 3         # center_shift_limit — center shifts
DEFAULT_BREAKOUT_SHARE = 1.0 / 3.0   # breakout_share — share of W for a breakout
DEFAULT_HISTORY_LIMIT = 2000     # history limit (analyst_prices rows)
DEFAULT_HISTORY_TRIM_SHARE = 0.25

# --- Averaging strategies -----------------------------------------------
STRATEGIES = ('equal', 'sum_prev', 'double', 'triple')
DEFAULT_STRATEGY = 'equal'
DEFAULT_LEVERAGE = 10.0
DEFAULT_MAX_COUNT = 10
DEFAULT_BREAKEVEN = 1.5
DEFAULT_BETA_TF = 1.0        # slope multiplier β_tf in side targets

# --- Side availability zones (share of channel width) -------------------
DEFAULT_EDGE_DEAD_ZONE = 0.10
DEFAULT_LONG_ZONE_UPPER = 0.70
DEFAULT_SHORT_ZONE_LOWER = 0.30

# --- Source-analyst logic ----------------------------------------------
LOGIC_AND = 'and'
LOGIC_OR = 'or'
LOGIC_NOT = 'not'
LOGIC_XOR = 'xor'
LOGIC_OPS = (LOGIC_AND, LOGIC_OR, LOGIC_NOT, LOGIC_XOR)
DEFAULT_SOURCE_LOGIC = LOGIC_AND

SOURCE_STATUS_NONE = 'none'
SOURCE_STATUS_OK = 'source_ok'
SOURCE_STATUS_UNAVAILABLE = 'source_unavailable'
SOURCE_STATUS_STALE = 'source_stale'
SOURCE_STATUS_LABELS = {
    SOURCE_STATUS_NONE: 'no source',
    SOURCE_STATUS_OK: 'source ok',
    SOURCE_STATUS_UNAVAILABLE: 'source unavailable',
    SOURCE_STATUS_STALE: 'source stale',
}

REASON_PRICE_DEAD_ZONE = 'price_in_edge_dead_zone'
REASON_PRICE_OUTSIDE_LONG_ZONE = 'price_outside_long_zone'
REASON_PRICE_OUTSIDE_SHORT_ZONE = 'price_outside_short_zone'
REASON_SOURCE_LOGIC_DENIED = 'source_logic_denied'

# --- Channel states -----------------------------------------------------
STATE_ACTIVE = 'active'
STATE_BUILDING = 'building'
STATE_PREVIOUS = 'previous'

# --- Recalculation actions ----------------------------------------------
ACTION_NONE = 'none'
ACTION_BOOTSTRAP = 'bootstrap'
ACTION_NEW_CHANNEL = 'new_channel'
ACTION_REBUILD = 'rebuild'
ACTION_REINIT = 'reinit'

# --- Statuses -----------------------------------------------------------
STATUS_OK = 'ok'
STATUS_OK_PARTIAL = 'ok_partial'
STATUS_BUILDING = 'building'
STATUS_CHANNEL_INVALID = 'channel_invalid'
STATUS_INSUFFICIENT_DATA = 'insufficient_data'
STATUS_GEOMETRY_IMPOSSIBLE = 'geometry_impossible'
STATUS_BUILDING_REFUSED = 'building_refused'
STATUS_NO_SOURCE = 'no_source'
STATUS_UNSUPPORTED_TIMEFRAME = 'unsupported_timeframe'
STATUS_REINIT = 'reinit'

STATUS_LABELS = {
    STATUS_OK: 'working channel',
    STATUS_OK_PARTIAL: 'working channel (one side)',
    STATUS_BUILDING: 'building new tube',
    STATUS_CHANNEL_INVALID: 'channel invalid — both sides below breakeven',
    STATUS_INSUFFICIENT_DATA: 'not enough data',
    STATUS_GEOMETRY_IMPOSSIBLE: 'geometry impossible (Q ≤ 0 or A ≤ 0)',
    STATUS_BUILDING_REFUSED: 'new tube refused',
    STATUS_NO_SOURCE: 'no data from collector',
    STATUS_UNSUPPORTED_TIMEFRAME: 'unsupported timeframe',
    STATUS_REINIT: 'reinitializing after TF change',
}

# --- Timeframes ---------------------------------------------------------
SUPPORTED_TIMEFRAMES = (
    '1s', '5s', '15s', '30s',
    '1m', '5m', '15m', '30m', '1h', '2h', '4h', '1d',
)

# --- Contract with grid -------------------------------------------------
CONTRACT_FIELDS = (
    'allowed',
    'leverage',
    'averaging_strategy',
    'averaging_threshold_pnl',
    'max_averaging_count',
    'close_pnl',
    'liquidation_pnl',
    'breakeven_pnl',
)
