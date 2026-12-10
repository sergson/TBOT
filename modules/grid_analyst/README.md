# grid_analyst

`grid_analyst` builds a chain of trading channels in normalized PNL space and
publishes per-side parameter sets for `grid`.

The module contains no exchange client and no direct reads of other bots'
databases. It obtains candles and market metadata from a Collector through the
inter-bot exchange, and exposes one outgoing capability: `grid_parameters`.

## 1. Module layout

| File | Responsibility |
|---|---|
| `models.py` | bot lifecycle, collector exchange, persistence, recalculation, capability |
| `components.py` | form, card, PNL chart, Reset button, callbacks |
| `lib/types.py` | `Candle`, `Channel`, `RecalcInput`, `RecalcResult` |
| `lib/const.py` | states, actions, statuses, defaults, contract fields |
| `lib/pnl.py` | normalization, centrality, targets, drawdown, liquidation |
| `lib/overlaps.py` | shadow-overlap statistics |
| `lib/channels.py` | pure channel-chain state machine |
| `lib/store.py` | the only `lib` module with ORM access |

`types`, `const`, `pnl`, `overlaps` and `channels` are pure: no ORM, no Dash,
no database, no process clock. Time is passed as `now_ns`.

## 2. Data flow

```
collector.candles ─────┐
collector.market_info ─┤
                       ▼
              models._recalc_once
                       │  to_candles() → RecalcInput
                       ▼
              channels.recalc(inp)
                       │
                       ▼
                 RecalcResult
                       │
        ┌──────────────┼───────────────┐
        ▼              ▼               ▼
 store.upsert_   update_bot_config  store.save_prices
 parameters      (markers/p_ref)    (chart history)
```

The exchange mapping is:

```python
COLLECTOR_MAPPING = {
    'candles': ['candles', 'ohlcv'],
    'market_info': ['market_info', 'market_context'],
}
```

The analysis uses **closed candles only**. A candle is closed when
`open_ns + timeframe_seconds * 1e9 <= now_ns`. The current forming candle is
discarded by `closed_candles()`.

`market_info` supplies `timeframe`, `timeframe_seconds`, `exchange`,
`market_type`, `symbol`, `fast_mode` and `fetch_interval_seconds`. A timeframe
change from the Collector triggers a full chain reinitialization: the active
channel is closed, building candidates are dropped, a new generation is
created and `p_ref` is reset.

## 3. Channel model

All channel geometry is stored in normalized PNL coordinates with one common
reference price `p_ref`.

For a channel:

- `upper_at_open`, `lower_at_open` — boundaries at `opened_at_ns`;
- `width = W` — channel width;
- `slope = β` — boundary slope in PNL per timeframe step;
- `grid_step = A = W / (n + 1)`;
- `pos_avg` — weighted average entry in PNL space;
- `drawdown = D = A·n − PA`;
- `liquidation = Q = W − D`.

States:

- `active` — the channel currently used by the analysis;
- `previous` — a closed channel retained in the chain;
- `building` — a candidate that is not used for trading.

Only the active channel supplies the published trading parameters. A building
candidate is shown in the UI and may be promoted only after acceptance.

## 4. Chain lifecycle

### 4.1 Bootstrap

The first channel is built from a regression or range window. `p_ref` is
initialized from the last closed price. Geometry must satisfy
`A > 0`, `D >= 0`, `Q > 0`.

### 4.2 Breakout and confirmation

- `c0` — the first closed candle whose close is outside the active boundary.
- `c1` — a later closed candle whose close is beyond
  `breakout_share × W`.
- Confirmation search has no fixed candle limit.
- A new channel is anchored to the active boundary at `c0`.
- `c1` defines the slope through its high (up breakout) or low (down breakout).
- The old active channel is closed at `c0` after the new channel is accepted.

### 4.3 Width growth limits

For a breakout channel:

- width may grow until
  `t(c0) + 3 × (t(c1) − t(c0))`;
- width is capped at `3 × W_base`;
- `W_base` is the channel that supplied the breakout boundary.

Building channels expand only on the unanchored side:

- the anchored side stays on the predecessor boundary;
- the opposite side follows extremes;
- expansion stops at the time limit or at the width cap;
- after the stop the width is frozen.

Stale/validity rebuilds from an old line have no `c0/c1` pair, so they use the
size cap `3 × W_old` and do not apply the breakout time window.

### 4.4 Building breakout

A building candidate is a channel like any other. The same breakout detector is
used for it, on either side, without a fixed-side filter.

- The anchored side can break at any time.
- The expanding side can break only after width expansion stops; while width is
  growing, the boundary follows the price.
- A confirmed building breakout creates a new channel from the broken side.
- The failed candidate is replaced, not accumulated: the store keeps only the
  latest building revision.

### 4.5 Stale and validity loss

A channel is stale when all last `stale_candles` closed candles are outside its
boundaries. A channel loses validity when its raw targets fall below the
breakeven threshold. Both cases trigger a rebuild from the previous channel
line, with the same acceptance rules.

## 5. Acceptance

A candidate is accepted only when:

- `min_series` closed candles fit inside the channel;
- geometry is valid;
- the side targets are acceptable;
- the acceptance rules for a breakout/rebuild are satisfied.

Shifted-frame fitting is not used for breakout channels: the line remains
anchored to the predecessor boundary. If acceptance fails, the candidate is
kept as `building` with its rejection reason.

## 6. Side parameters

For each side (`long`, `short`):

- `allowed` — the side is permitted;
- `deny_reason` — comma-separated reasons;
- `leverage`;
- `averaging_strategy`;
- `averaging_threshold_pnl`;
- `max_averaging_count`;
- `close_pnl`;
- `liquidation_pnl`;
- `breakeven_pnl`.

A side is denied when:

- geometry is impossible;
- centrality is below `CENTRALITY_MIN`;
- the side target is below `breakeven_pnl`.

`leverage`, `strategy`, `max_count` and `breakeven_pnl` come from the bot config.
The analyst does not place orders and does not manage positions.

## 7. Grid capability

Capability: `grid_parameters`.

Envelope:

```json
{
  "recalculated_at_ns": 1700000000000000000,
  "generation": 3,
  "channel_id": 42,
  "timeframe": "1h",
  "timeframe_seconds": 3600,
  "stale": false,
  "status": "ok",
  "long":  { "allowed": true,  "...": "..." },
  "short": { "allowed": false, "deny_reason": "price_at_channel_edge" }
}
```

Side payload always carries the seven contract fields, plus:

- `allowed`;
- `deny_reason`;
- `side_target` — diagnostic used by grid to compare sides.

Values are present even when `allowed=false`; this allows the grid form to
prefill values and show the deny reason. Runtime grid must check `allowed`
itself and must not apply a denied side.

Grid integration:

- when an analyst is selected, the grid form prefetches the seven fields;
- on the first entry, grid considers only allowed sides and chooses the side
  with the larger `side_target` (tie: `long`);
- if no side is allowed, grid does not open a new position;
- an existing position keeps its direction; later analyst updates are applied
  only to that direction and only when `allowed=true`;
- runtime data is obtained only through `ExchangeHandle`, never by reading the
  analyst database;
- parameters are applied only for a newer `recalculated_at_ns`;
- an unfinished signal (`signal_flag=1`, `real_flag=0`) defers application;
- PNL fields use a `breakeven_pnl` hysteresis threshold; `max_averaging_count`
  is written to `max_averaging_count_initial`.

The capability is read from the analyst database, so it works while the analyst
bot is stopped.

## 8. Storage

Tables in the analyst bot database:

- `analyst_channels` — chain history and building candidates;
- `analyst_parameters` — latest per-side result;
- `analyst_prices` — PNL/price history for the chart.

Only the latest building candidate is stored. `clear_analysis()` removes
channels, parameters and price history; it is used by the Reset button.

## 9. UI

The bot card contains:

- configuration summary: collector, timeframe, strategy, thresholds,
  `p_ref`, generation, state;
- `ACTIVE CHANNEL` section: width, step, position, drawdown, liquidation,
  slope, `p`, centrality, overlaps, targets and deny reasons;
- `BUILDING CANDIDATE` section: own width, step, drawdown, liquidation,
  slope, position and rejection reason;
- PNL chart with high/low price lines;
- `Reset` button that stops the analyst, clears channels/parameters/prices,
  resets generation and `p_ref`, and restarts the bot if it was running.

## 10. Configuration

| Key | Meaning |
|---|---|
| `collector_bot_id` | collector used through the exchange |
| `leverage` | PNL normalization leverage |
| `averaging_strategy` | `equal` / `sum_prev` / `double` / `triple` |
| `max_averaging_count` | grid levels |
| `breakeven_pnl` | minimum acceptable side target |
| `breakout_share` | breakout threshold as a fraction of `W` |
| `min_series_length` | candles required for acceptance |
| `center_shift_limit` | centrality/shift parameter |
| `stale_candles` | stale window |
| `poll_interval_sec` | optional poll override |
| `history_limit` | price history limit |
| `history_trim_share` | history trim share |

## 11. Statuses and diagnostics

The card exposes the last status, reason, generation, active/building id,
`p_ref`, `stale` and `channel_valid`. A denied side shows its exact
`deny_reason`; the grid form shows the same reason during prefill.

The module never changes the grid configuration by itself. It only publishes
data; the grid decides whether and when to apply it.
