# modules/grid_analyst/models.py
# Copyright (c) 2026 sergson (https://github.com/sergson)
# Licensed under GNU General Public License v3.0
# DISCLAIMER: Trading cryptocurrencies involves significant risk.
# This software is for educational purposes only. Use at your own risk.

"""grid_analyst bot: lifecycle, storage, inter-bot contracts.

No calculations here — they live in `lib/` (see the module README). This file maps
the DB to `RecalcInput`, calls `channels.recalc()` and writes `RecalcResult`.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Any, Dict, List, Optional

from core import auto_reg, BaseBot
from core.database import (
    Boolean, Char, Float, Integer, Model, Selection,
    get_bot_config, update_bot_config, update_bot_status,
)
from core.logger import perf_logger

from .lib import channels, const, pnl
from .lib.store import AnalystStore
from .lib.types import Candle

logger = perf_logger.get_logger('grid_analyst', 'analytics')

# The only outgoing capability: parameter sets for grid.
ANALYST_CAPABILITY = 'grid_parameters'

COLLECTOR_MAPPING = {
    'candles': ['candles', 'ohlcv'],
    'market_info': ['market_info', 'market_context'],
}

# How many last closed candles to write to price history (for the card).
PRICE_HISTORY_POINTS = 300


# ----------------------------------------------------------------------
# Tables
# ----------------------------------------------------------------------
class AnalystChannels(Model):
    """Trading channel history (active, history, candidate)."""

    _name = 'analyst.channels'
    _table = 'analyst_channels'

    id = Integer(primary_key=True, autoincrement=True, required=True)
    state = Selection([('active', 'Active'),
                       ('building', 'Building'),
                       ('previous', 'Previous')], required=True)
    opened_at_ns = Integer(index=True)
    closed_at_ns = Integer()
    timeframe = Char()
    timeframe_seconds = Integer()
    upper_at_open = Float()
    lower_at_open = Float()
    channel_width = Float()
    channel_slope = Float()
    channel_center = Float()
    grid_step = Float()
    pos_avg = Float()
    strategy_drawdown = Float()
    liquidation_level = Float()
    max_averaging_count = Integer()
    averaging_strategy = Char()
    normalization_reference_price = Float()
    normalization_generation = Integer(index=True)
    confirm_at_ns = Integer()
    expand_until_ns = Integer()
    fixed_side = Char()
    width_limit = Float()
    valid = Boolean(default=True)
    invalid_reason = Char()


class AnalystParameters(Model):
    """Latest analyst result per side (long / short)."""

    _name = 'analyst.parameters'
    _table = 'analyst_parameters'

    id = Integer(primary_key=True, autoincrement=True, required=True)
    side = Selection([('long', 'Long'), ('short', 'Short')], required=True)
    recalculated_at_ns = Integer(index=True)
    channel_id = Integer(index=True)
    allowed = Boolean(default=False)
    deny_reason = Char()
    leverage = Float()
    averaging_strategy = Char()
    averaging_threshold_pnl = Float()
    max_averaging_count = Integer()
    close_pnl = Float()
    liquidation_pnl = Float()
    breakeven_pnl = Float()
    side_target = Float()
    price_position = Float()
    centrality = Float()
    upper_overlap = Float()
    lower_overlap = Float()
    grid_step = Float()
    pos_avg = Float()
    strategy_drawdown = Float()
    liquidation_level = Float()
    channel_width = Float()
    channel_slope = Float()
    normalization_generation = Integer()
    stale = Boolean(default=False)
    raw_target_long = Float()
    raw_target_short = Float()
    channel_valid = Boolean(default=False)


class AnalystPrices(Model):
    """PNL history for the card chart (own DB, not someone else's)."""

    _name = 'analyst.prices'
    _table = 'analyst_prices'

    timestamp = Integer(primary_key=True, required=True)
    pnl = Float()
    price = Float()
    high = Float()
    low = Float()
    tbot_utc_stamp_ns = Integer(index=True)


# ----------------------------------------------------------------------
# Module-level helper functions
# ----------------------------------------------------------------------
def to_candles(rows: Any) -> List[Candle]:
    """Collector rows -> Candle.

    Sparse and broken rows are dropped: a zero candle must not
    enter the calculation (Rule G — a gap means "no data").
    """
    result: List[Candle] = []
    for row in rows or []:
        try:
            ts = int(row.get('timestamp') or 0)
            high = float(row.get('high') or 0.0)
            low = float(row.get('low') or 0.0)
            close = float(row.get('close') or 0.0)
        except (AttributeError, TypeError, ValueError):
            continue
        if ts <= 0 or high <= 0.0 or low <= 0.0 or close <= 0.0:
            continue
        result.append(Candle(open_ns=ts, high=high, low=low, close=close))
    return result


def validate_market_info(info: Dict[str, Any]) -> Optional[str]:
    """Validate the supplied metadata. Returns the refusal reason or None."""
    if not info:
        return 'collector returned empty market_info'
    timeframe = info.get('timeframe')
    seconds = info.get('timeframe_seconds')
    if not timeframe:
        return 'collector did not report timeframe'
    try:
        seconds = int(seconds or 0)
    except (TypeError, ValueError):
        seconds = 0
    if seconds <= 0:
        return f'invalid TF duration: {info.get("timeframe_seconds")!r}'
    if timeframe not in const.SUPPORTED_TIMEFRAMES:
        return f'TF {timeframe!r} is outside the supported set'
    return None


def side_payload(row: Optional[dict]) -> dict:
    """Side set for grid.

    Values are passed even when `allowed=False`: this is needed to prefill
    the form and choose a side by `side_target`. The grid runtime must
    check `allowed` itself and not apply a forbidden side.
    """
    if not row:
        return {'allowed': False}
    payload: Dict[str, Any] = {
        'allowed': bool(row.get('allowed')),
        'deny_reason': row.get('deny_reason'),
        'side_target': row.get('side_target'),
    }
    for name in const.CONTRACT_FIELDS:
        if name == 'allowed':
            continue
        payload[name] = row.get(name)
    return payload


# ----------------------------------------------------------------------
# Bot
# ----------------------------------------------------------------------
@auto_reg
class GridAnalystBot(BaseBot):
    _name = "grid_analyst.bot"

    def __init__(self, bot_id: int, manager=None):
        super().__init__(bot_id, manager)
        self.config = get_bot_config(bot_id)
        self.logger = perf_logger.get_logger(
            f"grid_analyst_{bot_id}", "analytics")

        self.store = AnalystStore(self.env)
        self._collector_handle = None
        self._collector_id: Optional[int] = None
        self._market_info_cache: tuple = (0, None)

        self._tf_seconds = int(self.config.get('timeframe_seconds') or 0)
        self._last_closed_ts = int(self.config.get('_last_closed_ts') or 0)
        self._last_status = self.config.get('_last_status')
        self._last_reason = self.config.get('_last_reason')
        self._last_recalc_ns = int(self.config.get('_last_recalc_ns') or 0)
        self._live_anchor = self.config.get('_live_breakout_anchor')
        self._config_signature = self._hash_config(self.config)

    _CONFIG_KEYS = (
        'collector_bot_id', 'leverage', 'averaging_strategy',
        'max_averaging_count', 'breakeven_pnl', 'breakout_share',
        'min_series_length', 'center_shift_limit',
        'stale_candles',
        'poll_interval_sec', 'history_limit', 'history_trim_share',
    )

    @classmethod
    def _hash_config(cls, cfg: dict) -> tuple:
        return tuple(str(cfg.get(k)) for k in cls._CONFIG_KEYS)

    # ------------------------------------------------------------------
    # Capability
    # ------------------------------------------------------------------
    def get_capabilities(self) -> Dict[str, Dict]:
        return {
            ANALYST_CAPABILITY: {
                "keywords": ["grid_parameters", "analyst_parameters",
                             "grid_params"],
                "getter": self._get_grid_parameters,
                "setter": None,
            },
        }

    async def _get_grid_parameters(self) -> Dict[str, Any]:
        """Latest result — from the DB, so it works after a stop too.

        Response: envelope (calculation moment, generation, TF, stale) + each
        side's set in §7.2 contract terms.
        """
        try:
            snapshot = self.store.parameters_snapshot()
        except Exception as e:                     # DB unavailable
            self.logger.warning(f"get_grid_parameters: {e}")
            return {}

        if not snapshot['recalculated_at_ns']:
            return {}

        return {
            'recalculated_at_ns': snapshot['recalculated_at_ns'],
            'generation': snapshot['generation'],
            'channel_id': snapshot['channel_id'],
            'timeframe': self.config.get('timeframe'),
            'timeframe_seconds': int(
                self.config.get('timeframe_seconds') or 0),
            'stale': bool(snapshot['stale']),
            'status': self.config.get('_last_status'),
            'long': side_payload(snapshot['long']),
            'short': side_payload(snapshot['short']),
        }

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    async def start(self):
        if self.running:
            return
        self.running = True
        self._reset_runtime_state()

        try:
            self._read_params()
        except ValueError as e:
            self._abort(f'invalid configuration: {e}')
            return

        self._migrate_breakout_markers()

        if not await self._connect_collector():
            return

        info = await self._fetch_market_info(force=True)
        reason = validate_market_info(info)
        if reason:
            self._abort(reason)
            return
        # TF is also verified on startup: if the collector changed TF while
        # the analyst was stopped, this is a reinitialization, not a "chain continuation"
        self._apply_market_info(info)

        self.store.mark_stale(False)
        await self._recalc_once(force=True)

        self.task = asyncio.create_task(self._run())
        update_bot_status(self.bot_id, "running")
        self.logger.info(
            f"grid_analyst started: collector #{self._collector_id}, "
            f"TF {self.config.get('timeframe')}")

    async def stop(self):
        self.running = False
        if self.task:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
            self.task = None
        update_bot_status(self.bot_id, "stopped")
        self.logger.info("grid_analyst stopped")

    async def on_config_updated(self):
        """Config save: reload and recalculate immediately."""
        previous_collector = self.config.get('collector_bot_id')
        self.config = get_bot_config(self.bot_id) or {}
        if str(previous_collector) != str(self.config.get('collector_bot_id')):
            self._collector_handle = None
            if not await self._connect_collector():
                return
        self._last_closed_ts = 0
        await self._recalc_once(force=True)

    async def reset_channels(self):
        """Drop channels and the result, then build from scratch."""
        was_running = self.running
        if was_running:
            await self.stop()

        self.store.clear_analysis()
        generation = int(
            self.config.get('_normalization_generation') or 1) + 1
        patch = {
            '_normalization_generation': generation,
            '_norm_reference_price': None,
            '_last_closed_ts': 0,
            '_last_recalc_ns': 0,
            '_last_breakout_out_ts': 0,
            '_breakout_pending_until_ns': 0,
            '_breakout_marker_version': 2,
            '_last_channel_id': None,
            '_last_status': const.STATUS_REINIT,
            '_last_reason': 'channels reset',
        }
        update_bot_config(self.bot_id, patch)
        self.config.update(patch)
        self._last_closed_ts = 0
        self._last_recalc_ns = 0
        self._reset_runtime_state()
        self.logger.warning(
            f"channels reset: generation {generation}, bootstrap from scratch")

        if was_running:
            await self.start()

    # ------------------------------------------------------------------
    # Main loop
    # ------------------------------------------------------------------
    async def _run(self):
        while self.running:
            try:
                # 1) config change detection, even if the framework does not set config_dirty
                fresh = get_bot_config(self.bot_id) or {}
                if self._hash_config(fresh) != self._config_signature:
                    self.logger.info(
                        f"config changed externally: n="
                        f"{self.config.get('max_averaging_count')} -> "
                        f"{fresh.get('max_averaging_count')}")
                    self.config_dirty = True

                if self.config_dirty:
                    await self.on_config_updated()
                    self.config_dirty = False
                    self._config_signature = self._hash_config(self.config)
                    continue

                info = await self._fetch_market_info()
                if info:
                    self._apply_market_info(info)

                await self._recalc_once()
            except Exception as e:
                self.logger.error(f"grid_analyst loop: {e}", exc_info=True)

            # 2) sleep in short slices: react to a save in ~1s, not 60s
            for _ in range(self._live_interval()):
                if not self.running:
                    return
                await asyncio.sleep(1)
                if self.config_dirty:
                    break

    def _poll_interval(self) -> int:
        try:
            configured = int(self.config.get('poll_interval_sec') or 0)
        except (TypeError, ValueError):
            configured = 0
        if configured > 0:
            return max(configured, 1)
        tf = int(self.config.get('timeframe_seconds') or 0)
        if tf <= 0:
            return 10
        return max(5, min(tf // 4, 60))

    def _live_interval(self) -> int:
        """Live refresh: half of collector fetch interval."""
        try:
            fetch = int(self.config.get('fetch_interval_seconds') or 0)
        except (TypeError, ValueError):
            fetch = 0
        if fetch > 0:
            return max(1, fetch // 2)
        return self._poll_interval()

    # ------------------------------------------------------------------
    # Collector connection and metadata
    # ------------------------------------------------------------------
    async def _connect_collector(self) -> bool:
        raw_id = self.config.get('collector_bot_id')
        if not raw_id:
            self._abort('no collector selected (collector_bot_id)')
            return False
        try:
            collector_id = int(raw_id)
        except (TypeError, ValueError):
            self._abort(f'invalid collector_bot_id: {raw_id!r}')
            return False
        try:
            await self.setup_exchange(collector_id, COLLECTOR_MAPPING)
        except Exception as e:
            self._abort(f'collector capability unavailable: {e}')
            return False
        self._collector_id = collector_id
        self._collector_handle = self.get_exchange(collector_id)
        return self._collector_handle is not None

    async def _fetch_market_info(self, force: bool = False
                                 ) -> Optional[dict]:
        if not self._collector_handle:
            return None
        now_ns = self.get_time_ns()
        cached_at, cached = self._market_info_cache
        if not force and cached and now_ns - cached_at < 1_000_000_000:
            return cached
        try:
            info = await self._collector_handle.get('market_info')
        except Exception as e:
            self.logger.warning(f"market_info unavailable: {e}")
            self._market_info_cache = (now_ns, None)
            return None
        self._market_info_cache = (now_ns, info)
        return info

    def _apply_market_info(self, info: dict):
        """Write TF to config; on change — reinitialization (§3.10)."""
        if not info:
            return
        new_tf = info.get('timeframe')
        new_seconds = int(info.get('timeframe_seconds') or 0)
        old_seconds = int(self.config.get('timeframe_seconds') or 0)

        if old_seconds and new_seconds != old_seconds:
            self._reinit_on_tf_change(new_tf, new_seconds)
            return

        try:
            fetch_interval = int(info.get('fetch_interval_seconds') or 0)
        except (TypeError, ValueError):
            fetch_interval = 0
        patch = {}
        if self.config.get('timeframe') != new_tf \
                or old_seconds != new_seconds:
            patch.update({'timeframe': new_tf,
                          'timeframe_seconds': new_seconds})
            self._tf_seconds = new_seconds
        if fetch_interval > 0 and int(
                self.config.get('fetch_interval_seconds') or 0) != fetch_interval:
            patch['fetch_interval_seconds'] = fetch_interval
        if patch:
            update_bot_config(self.bot_id, patch)
            self.config.update(patch)

    def _reinit_on_tf_change(self, timeframe: str, seconds: int):
        """TF change: close the chain, new generation, new p_ref (§3.10)."""
        active = self.store.active_channel()
        now_ns = self.get_time_ns()
        if active is not None:
            self.store.deactivate(active.id, now_ns)
        self.store.drop_building_channels(int(
            self.config.get('_normalization_generation') or 1))
        generation = int(
            self.config.get('_normalization_generation') or 1) + 1
        self._clear_live_anchor()
        patch = {
            'timeframe': timeframe,
            'timeframe_seconds': int(seconds),
            '_live_breakout_anchor': None,
            '_normalization_generation': generation,
            '_norm_reference_price': None,
            '_last_closed_ts': 0,
            '_last_breakout_out_ts': 0,
            '_breakout_pending_until_ns': 0,
            '_breakout_marker_version': 2,
            '_last_status': const.STATUS_REINIT,
            '_last_reason': f'TF change: {timeframe}',
        }
        update_bot_config(self.bot_id, patch)
        self.config.update(patch)
        self._tf_seconds = int(seconds)
        self._last_closed_ts = 0
        self.logger.warning(
            f"TF changed to {timeframe!r} ({seconds}s) — reinitializing "
            f"chain, generation {generation}")

    # ------------------------------------------------------------------
    # Recalculation
    # ------------------------------------------------------------------
    async def _recalc_once(self, force: bool = False):
        if not self._collector_handle:
            return
        tf_seconds = int(self.config.get('timeframe_seconds') or 0)
        if tf_seconds <= 0:
            self._set_status(const.STATUS_UNSUPPORTED_TIMEFRAME,
                             'timeframe not supplied by the collector')
            return

        try:
            rows = await self._collector_handle.get(
                'candles', limit=const.FETCH_LIMIT)
        except Exception as e:
            self._set_status(const.STATUS_NO_SOURCE, f'candles: {e}')
            self.store.mark_stale(True)
            return

        candles = to_candles(rows)
        now_ns = self.get_time_ns()
        tf_ns = tf_seconds * 1_000_000_000
        if not candles:
            self._set_status(const.STATUS_INSUFFICIENT_DATA,
                             'no candles')
            self.store.mark_stale(True)
            return
        last = candles[-1]
        live = last if last.open_ns + tf_ns > now_ns else None
        closed = candles[:-1] if live is not None else candles
        if not closed:
            self._set_status(const.STATUS_INSUFFICIENT_DATA,
                             'no closed candles')
            self.store.mark_stale(True)
            return

        last_closed_ts = max(c.open_ns for c in closed)
        new_closed = force or last_closed_ts > self._last_closed_ts

        try:
            params = self._read_params()
        except ValueError as e:
            self._set_status(const.STATUS_GEOMETRY_IMPOSSIBLE, str(e))
            return

        generation = int(self.config.get('_normalization_generation') or 1)

        if new_closed:
            self._maybe_renormalize(params)
            active = self.store.active_channel()
            chain = self.store.chain(generation)
            p_ref = float(self.config.get('_norm_reference_price') or 0.0) or None

            result = channels.recalc(channels.RecalcInput(
                now_ns=now_ns,
                candles=candles,
                channel=active,
                p_ref=p_ref,
                leverage=params['leverage'],
                strategy=params['strategy'],
                max_count=params['max_count'],
                breakeven_pnl=params['breakeven_pnl'],
                generation=generation,
                tf_seconds=tf_seconds,
                chain=chain,
                breakout_share=params['breakout_share'],
                min_series=params['min_series'],
                center_shift=params['center_shift'],
                last_out_ts=int(self.config.get('_last_breakout_out_ts') or 0),
                stale_candles=params['stale_candles'],
                confirm_candles=int(params['min_series'])
                                + int(params['center_shift']) + 1,
                pending_until_ns=int(
                    self.config.get('_breakout_pending_until_ns') or 0),
                breakout_anchor=self._valid_live_anchor(active, generation),
            ))
            self._apply_result(result, closed, last_closed_ts, now_ns, params)
            self.store.mark_stale(False)
            params = self._read_params()
            generation = int(
                self.config.get('_normalization_generation') or 1)

        if live is not None:
            active = self.store.active_channel()
            p_ref = float(self.config.get('_norm_reference_price') or 0.0) or None
            if active is not None and p_ref:
                self._live_refresh(
                    closed, live, now_ns, params, p_ref, active, generation)


    # ------------------------------------------------------------------
    # Live candle, p/centrality, live-c0
    # ------------------------------------------------------------------
    def _valid_live_anchor(self, active, generation: int):
        anchor = self._live_anchor
        if not anchor or active is None:
            return None
        if int(anchor.get('channel_id') or 0) != int(active.id or 0):
            return None
        if int(anchor.get('generation') or 0) != int(generation):
            return None
        return anchor

    def _save_live_anchor(self, anchor: dict) -> None:
        self._live_anchor = anchor
        self.config['_live_breakout_anchor'] = anchor
        update_bot_config(self.bot_id,
                          {'_live_breakout_anchor': anchor})

    def _clear_live_anchor(self) -> None:
        if self._live_anchor is None and \
                self.config.get('_live_breakout_anchor') is None:
            return
        self._live_anchor = None
        self.config['_live_breakout_anchor'] = None
        update_bot_config(self.bot_id,
                          {'_live_breakout_anchor': None})

    def _update_live_anchor(self, active, params: dict, live: Candle,
                            p_ref: float, tf_ns: int, generation: int):
        if active is None:
            self._clear_live_anchor()
            return
        upper = active.upper_at(live.open_ns, tf_ns)
        lower = upper - active.width
        close_p = pnl.pnl_price(live.close, p_ref,
                                float(self.config.get('leverage') or 0.0))
        anchor = self._live_anchor
        if anchor is not None:
            if (int(anchor.get('channel_id') or 0) != int(active.id or 0)
                    or int(anchor.get('generation') or 0) != int(generation)):
                self._clear_live_anchor()
                anchor = None
            else:
                direction = anchor.get('direction')
                side = anchor.get('side') or (
                    'long' if direction == 'up' else 'short')
                if direction == 'up':
                    if close_p <= upper:
                        self._clear_live_anchor()
                        return
                else:
                    if close_p >= lower:
                        self._clear_live_anchor()
                        return
                if params.get(side, {}).get('allowed'):
                    self._clear_live_anchor()
                return

        high_p = pnl.pnl_price(live.high, p_ref,
                               float(self.config.get('leverage') or 0.0))
        low_p = pnl.pnl_price(live.low, p_ref,
                              float(self.config.get('leverage') or 0.0))
        up_pen = high_p - upper
        down_pen = lower - low_p
        if up_pen <= 0.0 and down_pen <= 0.0:
            return
        if up_pen > 0.0 and down_pen > 0.0:
            center = (upper + lower) / 2.0
            if close_p > center:
                direction = 'up'
            elif close_p < center:
                direction = 'down'
            else:
                direction = 'up' if up_pen >= down_pen else 'down'
        elif up_pen > 0.0:
            direction = 'up'
        else:
            direction = 'down'
        side = 'long' if direction == 'up' else 'short'
        if params.get(side, {}).get('allowed'):
            return
        level = upper if direction == 'up' else lower
        self._save_live_anchor({
            'direction': direction,
            'side': side,
            'ts_ns': int(live.open_ns),
            'level': float(level),
            'channel_id': active.id,
            'generation': int(generation),
        })

    def _params_changed(self, old: dict, new: dict, threshold: float) -> bool:
        for side in ('long', 'short'):
            old_row = old.get(side) or {}
            new_row = new.get(side) or {}
            if bool(old_row.get('allowed')) != bool(new_row.get('allowed')):
                return True
            if (old_row.get('deny_reason') or '') != \
                    (new_row.get('deny_reason') or ''):
                return True
            for field in ('close_pnl', 'side_target'):
                try:
                    if abs(float(new_row.get(field) or 0.0)
                           - float(old_row.get(field) or 0.0)) >= threshold:
                        return True
                except (TypeError, ValueError):
                    continue
        return False

    def _live_refresh(self, closed: List[Candle], live: Candle,
                      now_ns: int, params: dict, p_ref: float,
                      active, generation: int):
        tf_seconds = int(self.config.get('timeframe_seconds') or 0)
        tf_ns = tf_seconds * 1_000_000_000
        inp = channels.RecalcInput(
            now_ns=now_ns,
            candles=closed,
            channel=active,
            p_ref=p_ref,
            leverage=params['leverage'],
            strategy=params['strategy'],
            max_count=params['max_count'],
            breakeven_pnl=params['breakeven_pnl'],
            generation=generation,
            tf_seconds=tf_seconds,
            chain=self.store.chain(generation),
            breakout_share=params['breakout_share'],
            min_series=params['min_series'],
            center_shift=params['center_shift'],
            last_out_ts=int(self.config.get('_last_breakout_out_ts') or 0),
            stale_candles=params['stale_candles'],
            confirm_candles=int(params['min_series'])
                            + int(params['center_shift']) + 1,
            pending_until_ns=int(
                self.config.get('_breakout_pending_until_ns') or 0),
            breakout_anchor=self._live_anchor,
        )
        state = channels.state_for(
            inp, active, closed, p_ref, tf_ns, live=live)
        new_params = state['parameters']
        old = self.store.parameters_snapshot()
        threshold = abs(float(params['breakeven_pnl'])) / 3.0
        significant = self._params_changed(old, new_params, threshold)
        old_recalc = int(old.get('recalculated_at_ns') or 0)
        recalc_ts = now_ns if (significant or old_recalc <= 0) else old_recalc
        self.store.upsert_parameters(
            recalc_ts, active.id, new_params, generation)
        self._save_prices([], p_ref, live=live)
        self._update_live_anchor(
            active, new_params, live, p_ref, tf_ns, generation)
        if significant:
            self._last_recalc_ns = now_ns

    def _read_params(self) -> dict:
        leverage = float(self.config.get('leverage') or 0.0)
        strategy = (self.config.get('averaging_strategy')
                    or const.DEFAULT_STRATEGY)
        try:
            max_count = int(self.config.get('max_averaging_count') or 0)
        except (TypeError, ValueError):
            max_count = 0
        breakeven = float(self.config.get('breakeven_pnl') or 0.0)

        if leverage <= 0.0:
            raise ValueError('leverage must be > 0')
        if strategy not in const.STRATEGIES:
            raise ValueError(f'unknown strategy {strategy!r}')
        if max_count <= 0:
            raise ValueError('max_averaging_count must be > 0')
        if breakeven < 0.0:
            raise ValueError('breakeven_pnl must be >= 0')

        def _num(key, default):
            try:
                return float(self.config.get(key) or default)
            except (TypeError, ValueError):
                return float(default)

        stale_candles = int(_num('stale_candles',
                                 const.DEFAULT_STALE_CANDLES))
        stale_candles = max(0, min(stale_candles, 100))

        return {
            'leverage': leverage,
            'strategy': strategy,
            'max_count': max_count,
            'breakeven_pnl': breakeven,
            'breakout_share': _num('breakout_share',
                                   const.DEFAULT_BREAKOUT_SHARE),
            'min_series': int(_num('min_series_length',
                                   const.DEFAULT_MIN_SERIES)),
            'center_shift': int(_num('center_shift_limit',
                                     const.DEFAULT_CENTER_SHIFT)),
            'stale_candles': stale_candles,
        }

    def _apply_result(self, result, closed: List[Candle], last_closed_ts: int,
                      now_ns: int, params: dict):
        channel_id: Optional[int] = None
        active = self.store.active_channel()

        if result.accepted and result.channel is not None:
            if result.deactivate_channel_id:
                closed_at = int(result.closed_at_ns or now_ns)
                if (active is not None
                        and active.id == result.deactivate_channel_id):
                    closed_at = max(closed_at, int(active.opened_at_ns))
                self.store.deactivate(
                    result.deactivate_channel_id, closed_at)
            # Bootstrap is a temporary candidate, not a channel anchor.
            self.store.drop_bootstrap_channels(int(result.generation))
            # One row per anchor: promote an existing building at the
            # same anchor; keep all other building anchors for the chart.
            channel_id = self.store.promote_or_create_channel(result.channel)
        else:
            # building — visualization only; active is not replaced
            if (result.channel is not None
                    and result.channel.state == const.STATE_BUILDING):
                self.store.upsert_building_channel(
                    result.channel, result.reason)

            if active is not None:
                channel_id = active.id
                refreshed = channels.refresh_geometry(
                    active, params['strategy'], params['max_count'])
                if refreshed != active:
                    self.store.update_geometry(active.id, refreshed)
                self.store.set_valid(
                    active.id,
                    result.status != const.STATUS_CHANNEL_INVALID,
                    result.reason or const.STATUS_CHANNEL_INVALID)

        # confirmation series closed by timeout — the candidate is no longer relevant
        if result.reason == const.REASON_BREAKOUT_TIMEOUT:
            self.store.drop_building_channels(int(result.generation))

        if result.action == const.ACTION_NEW_CHANNEL:
            self._clear_live_anchor()
        self.store.upsert_parameters(
            now_ns, channel_id, result.parameters, result.generation)
        self._save_prices(closed, result.p_ref)

        patch = {
            '_norm_reference_price': result.p_ref or None,
            '_normalization_generation': int(result.generation),
            '_last_closed_ts': int(last_closed_ts),
            '_last_recalc_ns': int(now_ns),
            '_last_status': result.status,
            '_last_reason': result.reason,
            '_last_breakout_out_ts': int(result.last_out_ts or 0),
            '_breakout_pending_until_ns': int(result.pending_until_ns or 0),
            '_last_channel_id': channel_id,
        }
        update_bot_config(self.bot_id, patch)
        self.config.update(patch)

        self._last_closed_ts = last_closed_ts
        self._last_recalc_ns = now_ns
        self._set_status(result.status, result.reason)

        if result.action != const.ACTION_NONE:
            self.logger.info(
                f"recalc action={result.action} status={result.status} "
                f"channel={channel_id} p_ref={result.p_ref:.6g} "
                f"pending={result.pending_until_ns}")
        elif result.status != const.STATUS_OK:
            self.logger.debug(
                f"recalc status={result.status} reason={result.reason}")


    def _save_prices(self, closed: List[Candle], p_ref: float,
                     live: Optional[Candle] = None):
        if not p_ref or p_ref <= 0.0:
            return
        tail = closed[-PRICE_HISTORY_POINTS:]
        points = [
            {
                'timestamp': int(candle.open_ns),
                'pnl': pnl.pnl_price(candle.close, p_ref,
                                     float(self.config.get('leverage') or 0.0)),
                'price': float(candle.close),
                'high': float(candle.high),
                'low': float(candle.low),
                'tbot_utc_stamp_ns': int(self.get_time_ns()),
            }
            for candle in tail
        ]
        if live is not None:
            points.append({
                'timestamp': int(live.open_ns),
                'pnl': pnl.pnl_price(live.close, p_ref,
                                     float(self.config.get('leverage') or 0.0)),
                'price': float(live.close),
                'high': float(live.high),
                'low': float(live.low),
                'tbot_utc_stamp_ns': int(self.get_time_ns()),
            })
        try:
            self.store.save_prices(points)
        except Exception as e:
            self.logger.warning(f"saving price history failed: {e}")


    # ------------------------------------------------------------------
    # History limit and renormalization (§3.11)
    # ------------------------------------------------------------------
    def _maybe_renormalize(self, params: dict):
        try:
            limit = int(self.config.get('history_limit')
                        or const.DEFAULT_HISTORY_LIMIT)
        except (TypeError, ValueError):
            limit = const.DEFAULT_HISTORY_LIMIT
        if limit <= 0 or self.store.count_prices() <= limit:
            return

        last = self.store.last_closed_price()
        new_ref = float((last or {}).get('price') or 0.0)
        old_ref = float(self.config.get('_norm_reference_price') or 0.0)
        if new_ref <= 0.0 or old_ref <= 0.0:
            return

        try:
            scale = pnl.renorm_scale(old_ref, new_ref)
        except ValueError:
            return
        shift = pnl.renorm_shift(scale, params['leverage'])
        generation_old = int(
            self.config.get('_normalization_generation') or 1)
        generation_new = generation_old + 1

        for channel in self.store.chain(generation_old):
            transformed = replace(
                channels.renormalize_channel(channel, scale, shift),
                normalization_generation=generation_new)
            self.store.update_geometry(channel.id, transformed)

        self.store.renormalize_prices(scale, shift)
        self.store.renormalize_parameters(scale)

        try:
            share = float(self.config.get('history_trim_share')
                          or const.DEFAULT_HISTORY_TRIM_SHARE)
        except (TypeError, ValueError):
            share = const.DEFAULT_HISTORY_TRIM_SHARE
        share = min(max(share, 0.0), 0.9)
        removed = self.store.trim_prices(int(limit * (1.0 - share)))

        patch = {
            '_norm_reference_price': new_ref,
            '_normalization_generation': generation_new,
        }
        update_bot_config(self.bot_id, patch)
        self.config.update(patch)
        self.logger.warning(
            f"renormalized: p_ref {old_ref:.6g} -> {new_ref:.6g} "
            f"(r={scale:.6f}), generation {generation_new}, "
            f"trimmed {removed} price rows")

    # ------------------------------------------------------------------
    # Service
    # ------------------------------------------------------------------
    def _migrate_breakout_markers(self):
        """One-time reset of old-format markers."""
        try:
            version = int(self.config.get('_breakout_marker_version') or 0)
        except (TypeError, ValueError):
            version = 0
        if version >= 2:
            return
        patch = {
            '_last_breakout_out_ts': 0,
            '_breakout_pending_until_ns': 0,
            '_breakout_marker_version': 2,
        }
        update_bot_config(self.bot_id, patch)
        self.config.update(patch)
        self.logger.info("breakout markers migrated to v2")


    def _reset_runtime_state(self):
        self._tf_seconds = int(self.config.get('timeframe_seconds') or 0)
        self._last_closed_ts = int(self.config.get('_last_closed_ts') or 0)
        self._last_recalc_ns = int(self.config.get('_last_recalc_ns') or 0)
        self._live_anchor = self.config.get('_live_breakout_anchor')
        self._market_info_cache = (0, None)

    def _set_status(self, status: str, reason: Optional[str] = None):
        changed = (status != self._last_status
                   or reason != self._last_reason)
        self._last_status = status
        self._last_reason = reason
        if not changed:
            return
        patch = {'_last_status': status, '_last_reason': reason}
        try:
            update_bot_config(self.bot_id, patch)
            self.config.update(patch)
        except Exception as e:
            self.logger.debug(f"persisting status failed: {e}")

    def _abort(self, reason: str):
        self.running = False
        self._set_status(const.STATUS_NO_SOURCE, reason)
        self.logger.error(f"grid_analyst start refused: {reason}")
        try:
            update_bot_status(self.bot_id, 'stopped')
        except Exception as e:
            self.logger.warning(f"update_bot_status failed: {e}")

    def _close_db(self):
        if hasattr(self, 'env'):
            self.env.close()
