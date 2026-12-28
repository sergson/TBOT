# modules/grid_analyst/lib/store.py
# Copyright (c) 2026 sergson (https://github.com/sergson)
# Licensed under GNU General Public License v3.0
# DISCLAIMER: Trading cryptocurrencies involves significant risk.
# This software is for educational purposes only. Use at your own risk.
# v 0.6.0.1

"""grid_analyst storage layer: reading and writing through the ORM (`env`).

No formulas here: only mapping DB rows to `Channel` and back, upserting
the result, and service operations on price history (for the history limit).
"""

from __future__ import annotations
from typing import Optional
from . import const
from .types import Channel
from dataclasses import replace


class AnalystStore:
    CHANNELS = 'analyst.channels'
    PARAMETERS = 'analyst.parameters'
    PRICES = 'analyst.prices'

    def __init__(self, env):
        self.env = env
        self._ensure_channel_columns()

    def _ensure_channel_columns(self) -> None:
        """Add window metadata to an existing channels table."""
        try:
            if 'analyst_channels' not in self.env.list_tables():
                return
            with self.env.lock:
                cols = {
                    row[1] for row in self.env.conn.execute(
                        'PRAGMA table_info(analyst_channels)')
                }
                for name, ddl in (
                    ('confirm_at_ns', 'INTEGER DEFAULT 0'),
                    ('expand_until_ns', 'INTEGER DEFAULT 0'),
                    ('fixed_side', 'TEXT DEFAULT \'\''),
                    ('width_limit', 'REAL DEFAULT 0'),
                    ('breakout_at_ns', 'INTEGER DEFAULT 0'),
                    ('breakout_level', 'REAL DEFAULT 0'),
                    ('breakout_direction', 'TEXT DEFAULT \'\''),
                    ('breakout_confirm_at_ns', 'INTEGER DEFAULT 0'),
                    ('breakout_anchor_at_ns', 'INTEGER DEFAULT 0'),
                    ('breakout_anchor_level', 'REAL DEFAULT 0'),
                ):
                    if name not in cols:
                        self.env.conn.execute(
                            f'ALTER TABLE analyst_channels ADD COLUMN '
                            f'{name} {ddl}')
                self.env.conn.commit()
        except Exception:
            # New DBs are created from the model with these columns.
            pass

    # ------------------------------------------------------------------
    # Channels
    # ------------------------------------------------------------------
    @staticmethod
    def _to_channel(row: dict) -> Channel:
        return Channel(
            id=int(row['id']),
            state=row.get('state') or const.STATE_ACTIVE,
            opened_at_ns=int(row.get('opened_at_ns') or 0),
            closed_at_ns=row.get('closed_at_ns'),
            upper_at_open=float(row.get('upper_at_open') or 0.0),
            lower_at_open=float(row.get('lower_at_open') or 0.0),
            width=float(row.get('channel_width') or 0.0),
            slope=float(row.get('channel_slope') or 0.0),
            grid_step=float(row.get('grid_step') or 0.0),
            pos_avg=float(row.get('pos_avg') or 0.0),
            drawdown=float(row.get('strategy_drawdown') or 0.0),
            liquidation=float(row.get('liquidation_level') or 0.0),
            normalization_generation=int(
                row.get('normalization_generation') or 0),
            timeframe_seconds=int(row.get('timeframe_seconds') or 0),
            confirm_at_ns=int(row.get('confirm_at_ns') or 0),
            expand_until_ns=int(row.get('expand_until_ns') or 0),
            fixed_side=row.get('fixed_side') or '',
            width_limit=float(row.get('width_limit') or 0.0),
            breakout_at_ns=int(row.get('breakout_at_ns') or 0),
            breakout_level=float(row.get('breakout_level') or 0.0),
            breakout_direction=row.get('breakout_direction') or '',
            breakout_confirm_at_ns=int(
                row.get('breakout_confirm_at_ns') or 0),
            breakout_anchor_at_ns=int(
                row.get('breakout_anchor_at_ns') or 0),
            breakout_anchor_level=float(
                row.get('breakout_anchor_level') or 0.0),
        )

    @staticmethod
    def _channel_values(channel: Channel) -> dict:
        return {
            'state': channel.state,
            'opened_at_ns': int(channel.opened_at_ns),
            'closed_at_ns': channel.closed_at_ns,
            'timeframe_seconds': int(channel.timeframe_seconds),
            'upper_at_open': channel.upper_at_open,
            'lower_at_open': channel.lower_at_open,
            'channel_width': channel.width,
            'channel_slope': channel.slope,
            'channel_center': channel.center_at(
                channel.opened_at_ns, channel.timeframe_seconds * 1_000_000_000),
            'grid_step': channel.grid_step,
            'pos_avg': channel.pos_avg,
            'strategy_drawdown': channel.drawdown,
            'liquidation_level': channel.liquidation,
            'normalization_generation': int(
                channel.normalization_generation),
            'confirm_at_ns': int(channel.confirm_at_ns),
            'expand_until_ns': int(channel.expand_until_ns),
            'fixed_side': channel.fixed_side,
            'width_limit': float(channel.width_limit),
            'breakout_at_ns': int(channel.breakout_at_ns),
            'breakout_level': float(channel.breakout_level),
            'breakout_direction': channel.breakout_direction,
            'breakout_confirm_at_ns': int(channel.breakout_confirm_at_ns),
            'breakout_anchor_at_ns': int(channel.breakout_anchor_at_ns),
            'breakout_anchor_level': float(channel.breakout_anchor_level),
            'valid': True,
            'invalid_reason': None,
        }

    def chain(self, generation: Optional[int] = None) -> list[Channel]:
        domain = []
        if generation is not None:
            domain = [('normalization_generation', '=', int(generation))]
        rows = self.env[self.CHANNELS].search(
            domain, order='opened_at_ns ASC').read()
        return [self._to_channel(r) for r in rows]

    def active_channel(self) -> Optional[Channel]:
        rows = self.env[self.CHANNELS].search(
            [('state', '=', const.STATE_ACTIVE)],
            order='id DESC', limit=1).read()
        return self._to_channel(rows[0]) if rows else None

    def create_channel(self, channel: Channel) -> int:
        recs = self.env[self.CHANNELS].create([self._channel_values(channel)])
        return int(recs[0].id) if recs else 0

    def deactivate(self, channel_id: int, closed_at_ns: int) -> None:
        if not channel_id:
            return
        recs = self.env[self.CHANNELS].search(
            [('id', '=', int(channel_id))], limit=1)
        if recs:
            recs[0].write({'state': const.STATE_PREVIOUS,
                           'closed_at_ns': int(closed_at_ns)})

    def close_channel(self, channel_id: int,
                      closed_at_ns: int) -> None:
        """End a channel at its child c0; keep it for the chart."""
        if not channel_id:
            return
        recs = self.env[self.CHANNELS].search(
            [('id', '=', int(channel_id))], limit=1)
        if recs:
            recs[0].write({'closed_at_ns': int(closed_at_ns)})

    def set_valid(self, channel_id: int, valid: bool,
                  reason: Optional[str] = None) -> None:
        """Validity flag and reason — for diagnostics in the DB."""
        if not channel_id:
            return
        recs = self.env[self.CHANNELS].search(
            [('id', '=', int(channel_id))], limit=1)
        if recs:
            recs[0].write({'valid': bool(valid),
                           'invalid_reason': None if valid else reason})

    def update_geometry(self, channel_id: int, channel: Channel) -> None:
        recs = self.env[self.CHANNELS].search(
            [('id', '=', int(channel_id))], limit=1)
        if recs:
            recs[0].write(self._channel_values(channel))

    def update_breakout(self, channel_id: int, breakout: dict) -> None:
        recs = self.env[self.CHANNELS].search(
            [('id', '=', int(channel_id))], limit=1)
        if recs:
            recs[0].write({
                'breakout_at_ns': int(breakout.get('at_ns') or 0),
                'breakout_level': float(breakout.get('level') or 0.0),
                'breakout_direction': breakout.get('direction') or '',
                'breakout_confirm_at_ns': int(
                    breakout.get('confirm_at_ns') or 0),
                'breakout_anchor_at_ns': int(
                    breakout.get('anchor_at_ns') or 0),
                'breakout_anchor_level': float(
                    breakout.get('anchor_level') or 0.0),
            })

    def clear_breakout(self, channel_id: int) -> None:
        self.update_breakout(channel_id, {})

    # ------------------------------------------------------------------
    # Per-side result
    # ------------------------------------------------------------------
    @staticmethod
    def _parameter_values(side: str, row: dict, recalc_at_ns: int,
                          channel_id: Optional[int], generation: int,
                          stale: bool) -> dict:
        return {
            'side': side,
            'recalculated_at_ns': int(recalc_at_ns),
            'channel_id': int(channel_id) if channel_id else None,
            'allowed': bool(row.get('allowed')),
            'deny_reason': row.get('deny_reason'),
            'leverage': row.get('leverage'),
            'averaging_strategy': row.get('averaging_strategy'),
            'averaging_threshold_pnl': row.get('averaging_threshold_pnl'),
            'max_averaging_count': row.get('max_averaging_count'),
            'close_pnl': row.get('close_pnl'),
            'liquidation_pnl': row.get('liquidation_pnl'),
            'breakeven_pnl': row.get('breakeven_pnl'),
            'side_target': row.get('side_target'),
            'price_position': row.get('price_position'),
            'centrality': row.get('centrality'),
            'upper_overlap': row.get('upper_overlap'),
            'lower_overlap': row.get('lower_overlap'),
            'grid_step': row.get('grid_step'),
            'pos_avg': row.get('pos_avg'),
            'strategy_drawdown': row.get('strategy_drawdown'),
            'liquidation_level': row.get('liquidation_level'),
            'channel_width': row.get('channel_width'),
            'channel_slope': row.get('channel_slope'),
            'normalization_generation': int(generation),
            'stale': bool(stale),
            'raw_target_long': row.get('raw_target_long'),
            'raw_target_short': row.get('raw_target_short'),
            'channel_valid': row.get('channel_valid'),
        }

    def upsert_parameters(self, recalc_at_ns: int, channel_id: Optional[int],
                          parameters: dict, generation: int,
                          stale: bool = False) -> None:
        manager = self.env[self.PARAMETERS]
        for side in ('long', 'short'):
            row = parameters.get(side) or {'allowed': False}
            values = self._parameter_values(
                side, row, recalc_at_ns, channel_id, generation, stale)
            records = manager.search([('side', '=', side)], limit=1)
            if records:
                records[0].write(values)
            else:
                manager.create([values])

    def parameters_snapshot(self) -> dict:
        """Latest result: side rows + envelope for the contract."""
        rows = self.env[self.PARAMETERS].search([]).read()
        result: dict = {
            'long': None,
            'short': None,
            'recalculated_at_ns': 0,
            'generation': 0,
            'channel_id': None,
            'channel_slope': None,
            'stale': False,
        }
        for row in rows:
            side = row.get('side')
            if side not in ('long', 'short'):
                continue
            result[side] = row
            recalc = int(row.get('recalculated_at_ns') or 0)
            if recalc >= result['recalculated_at_ns']:
                result['recalculated_at_ns'] = recalc
                result['generation'] = int(
                    row.get('normalization_generation') or 0)
                result['channel_id'] = row.get('channel_id')
                result['channel_slope'] = row.get('channel_slope')
                result['stale'] = bool(row.get('stale'))
        return result

    def mark_stale(self, stale: bool) -> None:
        manager = self.env[self.PARAMETERS]
        for side in ('long', 'short'):
            records = manager.search([('side', '=', side)])
            if records:
                records[0].write({'stale': bool(stale)})

    def renormalize_parameters(self, scale: float) -> None:
        """Scale the result's PNL differences after renormalization."""
        fields = ('averaging_threshold_pnl', 'close_pnl', 'liquidation_pnl',
                  'side_target', 'upper_overlap', 'lower_overlap', 'pos_avg',
                  'grid_step', 'strategy_drawdown', 'liquidation_level',
                  'channel_width', 'channel_slope')
        rows = self.env[self.PARAMETERS].search([]).read()
        manager = self.env[self.PARAMETERS]
        for row in rows:
            values = {}
            for name in fields:
                value = row.get(name)
                if value is not None:
                    values[name] = float(value) * scale
            if values:
                manager.search(
                    [('id', '=', int(row['id']))], limit=1)[0].write(values)

    # ------------------------------------------------------------------
    # Price history (for the card chart and the history limit)
    # ------------------------------------------------------------------
    def save_prices(self, points: list[dict]) -> int:
        if not points:
            return 0
        manager = self.env[self.PRICES]
        timestamps = [int(p['timestamp']) for p in points]
        records = manager.search([('timestamp', 'in', timestamps)])
        existing = {int(rec.timestamp): rec for rec in records}
        new_rows = []
        for p in points:
            ts = int(p['timestamp'])
            values = {
                'timestamp': ts,
                'pnl': float(p['pnl']),
                'price': float(p['price']),
                'high': (float(p['high']) if p.get('high') is not None
                         else None),
                'low': (float(p['low']) if p.get('low') is not None
                        else None),
                'tbot_utc_stamp_ns': int(p.get('tbot_utc_stamp_ns') or 0),
            }
            rec = existing.get(ts)
            if rec is not None:
                rec.write(values)
            else:
                new_rows.append(values)
        if new_rows:
            manager.create(new_rows)
        return len(new_rows)

    def clear_analysis(self) -> None:
        """Drop channels, parameters and price history — build from scratch."""
        for table in (self.CHANNELS, self.PARAMETERS, self.PRICES):
            rows = self.env[table].search([])
            if rows:
                rows.unlink()

    def count_prices(self) -> int:
        return int(self.env[self.PRICES].search_count([]))

    def last_price(self) -> Optional[dict]:
        rows = self.env[self.PRICES].search(
            [], order='timestamp DESC', limit=1).read()
        return rows[0] if rows else None

    def last_closed_price(self) -> Optional[dict]:
        """Last closed: the second-to-last row (the last one is live)."""
        rows = self.env[self.PRICES].search(
            [], order='timestamp DESC', limit=2).read()
        if len(rows) >= 2:
            return rows[1]
        return rows[0] if rows else None

    def price_series(self, limit: int = 500) -> list[dict]:
        rows = self.env[self.PRICES].search(
            [], order='timestamp DESC', limit=int(limit)).read()
        return sorted(rows, key=lambda r: int(r.get('timestamp') or 0))

    def trim_prices(self, keep: int) -> int:
        total = self.count_prices()
        if total <= keep:
            return 0
        manager = self.env[self.PRICES]
        oldest = manager.search(
            [], order='timestamp ASC', limit=max(total - int(keep), 1)).read()
        if not oldest:
            return 0
        cutoff = max(int(row['timestamp']) for row in oldest)
        records = manager.search([('timestamp', '<=', cutoff)])
        removed = len(records)
        if removed:
            records.unlink()
        return removed

    def renormalize_prices(self, scale: float, shift: float) -> None:
        """Affine PNL transform in the price history."""
        with self.env.lock:
            self.env.conn.execute(
                "UPDATE analyst_prices SET pnl = pnl * ? + ?",
                (float(scale), float(shift)))
            self.env.conn.commit()

    def upsert_building_channel(self, channel: Channel,
                                reason: Optional[str] = None) -> int:
        """One row per anchor; one bootstrap candidate.

        Bootstrap has no active channel yet, so it must update its single
        candidate instead of creating a row for every new candle anchor.
        """
        manager = self.env[self.CHANNELS]
        values = self._channel_values(
            replace(channel, state=const.STATE_BUILDING))
        values['valid'] = False
        values['invalid_reason'] = (reason or 'building_candidate')[:120]

        if (reason or '').startswith('bootstrap'):
            records = manager.search([
                ('state', '=', const.STATE_BUILDING),
                ('normalization_generation', '=',
                 int(channel.normalization_generation)),
                ('invalid_reason', 'like', 'bootstrap%'),
            ], order='id ASC')
            if records:
                records[0].write(values)
                if len(records) > 1:
                    records[1:].unlink()
                return int(records[0].id)

        records = manager.search([
            ('state', '=', const.STATE_BUILDING),
            ('opened_at_ns', '=', int(channel.opened_at_ns)),
            ('normalization_generation', '=', int(channel.normalization_generation)),
        ], limit=1)
        if records:
            records[0].write(values)
            return int(records[0].id)
        created = manager.create([values])
        return int(created[0].id) if created else 0

    def drop_bootstrap_channels(self, generation: int) -> int:
        """Remove the temporary bootstrap candidate once active exists."""
        manager = self.env[self.CHANNELS]
        rows = manager.search([
            ('state', '=', const.STATE_BUILDING),
            ('normalization_generation', '=', int(generation)),
            ('invalid_reason', 'like', 'bootstrap%'),
        ])
        if rows:
            n = len(rows)
            rows.unlink()
            return n
        return 0

    def promote_or_create_channel(self, channel: Channel) -> int:
        """Promote the channel at this anchor, or create it once."""
        values = self._channel_values(channel)
        records = self.env[self.CHANNELS].search([
            ('opened_at_ns', '=', int(channel.opened_at_ns)),
            ('normalization_generation', '=', int(channel.normalization_generation)),
        ], limit=1)
        if records:
            records[0].write(values)
            return int(records[0].id)
        return self.create_channel(channel)

    def drop_building_channel(self, channel_id: int) -> None:
        if not channel_id:
            return
        manager = self.env[self.CHANNELS]
        rows = manager.search([
            ('id', '=', int(channel_id)),
            ('state', '=', const.STATE_BUILDING),
        ], limit=1)
        if rows:
            rows[0].unlink()

    def drop_building_channels(self, generation: int) -> int:
        """Drop all non-accepted candidates."""
        manager = self.env[self.CHANNELS]
        rows = manager.search([('state', '=', const.STATE_BUILDING)])
        if rows:
            n = len(rows)
            rows.unlink()
            return n
        return 0




