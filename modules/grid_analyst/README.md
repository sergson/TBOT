# grid_analyst v 0.6.0.1

`grid_analyst` builds a chain of trading channels in normalized PNL space and
publishes final per-side parameter sets through the `grid_parameters`
capability.

The module contains no exchange client and no direct reads of other bots'
databases. It obtains candles and market metadata from a Collector through the
inter-bot exchange and may optionally obtain side-availability flags from
another `grid_analyst`. It exposes one outgoing capability: `grid_parameters`.

## 1. Module layout

| File | Responsibility |
|---|---|
| `models.py` | bot lifecycle, Collector exchange, optional source-analyst exchange, persistence, recalculation, capability |
| `components.py` | form, card, PNL chart, Reset button, callbacks |
| `lib/types.py` | `Candle`, `Channel`, `RecalcInput`, `RecalcResult` |
| `lib/const.py` | states, actions, statuses, zone and source defaults, contract fields |
| `lib/pnl.py` | normalization, centrality, side-zone admission, targets, drawdown, liquidation |
| `lib/overlaps.py` | shadow-overlap statistics |
| `lib/channels.py` | pure channel-chain state machine and final source-logic layer |
| `lib/store.py` | the only `lib` module with ORM access |

`types`, `const`, `pnl`, `overlaps` and `channels` are pure: no ORM, no Dash,
no database, no process clock. Time is passed as `now_ns`.

## 2. Data flow

```
collector.candles ------------+
collector.market_info --------+             source analyst
                              |             grid_parameters
                              v                    |
                    models._recalc_once <----------+
                              |
                              v
                    channels.recalc / state_for
                              |
                              v
                    channels.apply_side_source
                              |
                              v
                    channels.state_for result
                              |
             +----------------+----------------+
             |                |                |
             v                v                v
       store.upsert_     _publish_side_   store.save_prices
       parameters        diag (config)    (chart history)
```

Exchange mappings:

```python
COLLECTOR_MAPPING = {
    'candles': ['candles', 'ohlcv'],
    'market_info': ['market_info', 'market_context'],
}

SIDE_SOURCE_MAPPING = {
    'grid_parameters': ['grid_parameters', 'analyst_parameters',
                        'grid_params'],
}
```

The source analyst is read through the same inter-bot exchange mechanism used
by grid. It is queried once per `_recalc_once()` cycle; there is no separate
heartbeat, TTL, or source-pushed publication. The request frequency is the
consumer's own calculation frequency.

`market_info` supplies `timeframe`, `timeframe_seconds`, `exchange`,
`market_type`, `symbol`, `fast_mode` and `fetch_interval_seconds`. A timeframe
change from the Collector triggers a full chain reinitialization: the active
channel is closed, building candidates are dropped, a new generation is
created and `p_ref` is reset.

## 3. Closed and live data

- Closed candles drive channel geometry, breakouts, acceptance and validity.
- The forming/live candle participates in live position `p`, centrality and
  side-availability refresh.
- Full recalculation runs when a new closed candle arrives; live refresh runs
  each cycle while a live candle is available.
- Source-analyst data is also refreshed on every `_recalc_once()` cycle.

## 4. Channel model

All channel geometry is stored in normalized PNL coordinates with one common
reference price `p_ref`.

For a channel:

- `upper_at_open`, `lower_at_open` - boundaries at `opened_at_ns`;
- `width = W` - channel width;
- `slope = β` - boundary slope in PNL per timeframe step;
- `grid_step = A = W / (n + 1)`;
- `pos_avg` - weighted average entry in PNL space;
- `drawdown = D = A·n - PA`;
- `liquidation = Q = W - D`.

States:

- `active` - the channel currently used by the analysis;
- `previous` - a closed channel retained in the chain;
- `building` - a candidate that is not used for trading.

Only the active channel supplies the published trading parameters. A building
candidate is shown in the UI and may be promoted only after acceptance.

## 5. Chain lifecycle

### 5.1 Bootstrap

The first channel is built from a regression or range window. `p_ref` is
initialized from the last closed price. Geometry must satisfy
`A > 0`, `D >= 0`, `Q > 0`.

### 5.2 Breakout and confirmation (ZigZag)

For the ZigZag channel type:

- `c0` is the first closed candle whose close is outside the active boundary.
- `c1` is a later closed candle whose close is beyond
  `breakout_share × W`.
- ZigZag breakout confirmation is not bounded by a fixed candle count.
- A new channel is anchored to the active boundary at `c0`.
- `c1` defines the slope through its high (up breakout) or low (down breakout).
- The old active channel is closed at `c0` after the new channel is accepted.

### 5.3 Width growth limits

For a breakout channel:

- width may grow until `t(c0) + 3 × (t(c1) - t(c0))`;
- width is capped at `3 × W_base`;
- `W_base` is the channel that supplied the breakout boundary.

Building channels expand only on the unanchored side:

- the anchored side stays on the predecessor boundary;
- the opposite side follows extremes;
- expansion stops at the time limit or at the width cap;
- after the stop the width is frozen.

Stale/validity rebuilds from an old line have no `c0/c1` pair, so they use the
size cap `3 × W_old` and do not apply the breakout time window.

### 5.4 Building breakout

A building candidate is a channel like any other. The same breakout detector is
used for it, on either side, without a fixed-side filter.

- The anchored side can break at any time.
- The expanding side can break only after width expansion stops; while width is
  growing, the boundary follows the price.
- A confirmed building breakout creates a new channel from the broken side.
- The failed candidate is replaced, not accumulated: the store keeps only the
  latest building revision.

### 5.5 Stale and validity loss

A channel is stale when all last `stale_candles` closed candles are outside its
boundaries. A channel loses validity when its raw targets fall below the
breakeven threshold. Both cases trigger a rebuild from the previous channel
line, with the same acceptance rules.

### 5.6 Regression mode

`channel_type = Regression` uses the Regression state machine instead of the
ZigZag breakout path.

Regression semantics:

- the regression window length is
  `max(REGRESSION_FALLBACK_WINDOW, active_channel_length // 7)`, with a minimum
  of 5 candles and a bounded available-history requirement;
- B is the first raw-candle boundary crossing. B is persisted on the channel
  row (`breakout_at_ns`, `breakout_level`, `breakout_direction`, confirmation
  and anchor fields);
- B0 TTL is `min_series` timeframe steps: a pending B can be confirmed by TTL
  as well as by its price confirmation;
- a full return through the active boundary cancels a pending B and removes
  its associated building candidate;
- B anchor construction may shift the anchor back through the predecessor
  boundary; the candidate is accepted only when the pinned boundary passes the
  pinned-fit check;
- B and building processing take precedence over stale/invalid rebuild;
  stale/invalid rebuild is the last resort when no live B and no candidate
  remain;
- ZigZag and Regression therefore have different confirmation rules; the old
  "no fixed candle limit" statement applies to ZigZag, not to the Regression
  B0 TTL.

## 6. Acceptance

A candidate is accepted only when:

- `min_series` closed candles fit inside the channel;
- geometry is valid;
- the raw side targets satisfy the breakeven condition;
- the acceptance rules for a breakout/rebuild are satisfied.

Zones, source logic and price position do not affect `channel_valid` or channel
acceptance. A channel may be accepted and remain valid while both sides are
denied by the current zones or by the selected source logic.

Shifted-frame fitting is not used for ZigZag breakout channels: the line remains
anchored to the predecessor boundary. If acceptance fails, the candidate is
kept as `building` with its rejection reason.

## 7. Side parameters and zones

For each side (`long`, `short`):

- `allowed` - final side availability after zone and source logic;
- `deny_reason` - comma-separated final reasons;
- `leverage`;
- `averaging_strategy`;
- `averaging_threshold_pnl`;
- `max_averaging_count`;
- `close_pnl`;
- `liquidation_pnl`;
- `breakeven_pnl`.

Side targets use the effective slope `β·β_tf`; centrality applies to
both overlap and slope:

```text
T_long  = (O_down + β·β_tf)·c − D
T_short = (O_up   − β·β_tf)·c − D
```

`beta_tf` defaults to `1.0`, range `0..10`, step `0.1`. It affects side
targets and raw-target validity, not channel geometry.

### 7.1 Price-position zones

Use price position:

```text
p = (price - lower) / width
```

Defaults and ranges:

```text
edge_dead_zone   = 0.10, range 0..0.4
long_zone_upper  = 0.70, range 0..0.7
short_zone_lower = 0.30, range 0.3..1
```

Rules:

```text
dead zone: p < D or p > 1 - D
long:      D <= p <= L
short:     S < p <= 1 - D
```

With the defaults, long is `0.10..0.70` and short is `0.30..0.90`; the zones
overlap in `0.30..0.70`. This overlap is the current code behavior.

`CENTRALITY_MIN` remains only for overlap statistics and `c` diagnostics. It is
not a side-admission threshold.

A side is denied when:

- geometry is impossible;
- the side target is below `breakeven_pnl`;
- price is in the edge dead zone;
- price is outside that side's zone.

Deny reasons:

```text
price_in_edge_dead_zone
price_outside_long_zone
price_outside_short_zone
source_logic_denied
```

### 7.2 Source analyst

Configuration:

```text
side_source_bot_id   optional other grid_analyst id
side_logic_long      and / or / not / xor
side_logic_short     and / or / not / xor
```

Behavior:

- the UI lists all other `grid_analyst` bots except the current bot;
- no symbol, exchange, market-type or timeframe filter is applied;
- the source payload is the existing `grid_parameters` response;
- source side availability is the final `allowed` flag in that response;
- no new publication, heartbeat or TTL is added;
- source is checked once per consumer calculation cycle.

Let:

```text
A = own_allowed
B = source_allowed
```

The final truth-table layer is:

| A | B | AND | OR | NOT | XOR |
|---|---|---|---|---|---|
| 0 | 0 | 0 | 0 | 1 | 0 |
| 0 | 1 | 0 | 1 | 0 | 1 |
| 1 | 0 | 0 | 1 | 1 | 1 |
| 1 | 1 | 1 | 1 | 0 | 0 |

- `AND = A AND B`
- `OR = A OR B`
- `NOT = NOT B` (the source flag is negated; `A` is not used)
- `XOR = A XOR B`

The logic layer is applied last, after the own side result. It does not inspect
the reasons for a denial and may allow a side that the own bot denied. The
contract fields remain the own analyst's fields; the output format is unchanged
and `allowed` is the final field consumed by grid.

If the source is selected but unavailable or stale:

- logic is not applied;
- final `allowed` equals own `allowed`;
- diagnostics mark `source_unavailable` or `source_stale`.

Source diagnostics are stored in runtime config (`_side_source_diag`) with
`own_allowed`, `source_allowed`, `source_status`, `source_logic` and
`source_bot_id`. They are shown in the UI card and are not added to the
`grid_parameters` contract.

## 8. Grid integration

Published `allowed` is final. Grid uses it for opening side selection and for
the current position side handling.

- On first entry, grid considers only `allowed` sides and chooses the side with
  the larger `side_target` (tie: `long`).
- If no side is allowed, grid does not open a new position.
- An existing position keeps its direction; later analyst updates are applied
  only to that direction.
- Grid uses the analyst `close_pnl` as its close target.
- When the current side is denied and the position is open, grid steps
  `close_pnl` down toward breakeven over `analyst_close_steps` poll intervals.
- When the channel slope is opposite to the current side, grid uses
  `max(analyst_close, breakeven)`.
- Runtime data is obtained only through `ExchangeHandle`, never by reading the
  analyst database.
- PNL fields use a `breakeven_pnl` hysteresis threshold; `max_averaging_count`
  is written to `max_averaging_count_initial`.
- An unfinished signal (`signal_flag=1`, `real_flag=0`) defers application.

The capability is read from the analyst database, so it works while the analyst
bot is stopped.

## 9. Capability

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
  "short": { "allowed": false, "deny_reason": "price_outside_short_zone" }
}
```

Side payload always carries the seven contract fields, plus:

- `allowed`;
- `deny_reason`;
- `side_target` - diagnostic used by grid to compare sides.

Values are present even when `allowed=false`; this allows the grid form to
prefill values and show the deny reason. Runtime grid must check `allowed`
itself and must not apply a denied side for opening.

The envelope shape is unchanged by zones and source logic. Source diagnostics
are not part of this outgoing payload.

## 10. Storage

Tables in the analyst bot database:

- `analyst_channels` - chain history and building candidates;
- `analyst_parameters` - latest per-side result;
- `analyst_prices` - PNL/price history for the chart.

Only the latest building candidate is stored. `clear_analysis()` removes
channels, parameters and price history; it is used by the Reset button.

The source diagnostics live in bot runtime config under `_side_source_diag`;
no new database table is created.

## 11. UI

The bot card contains:

- configuration summary: collector, timeframe, channel type, strategy,
  thresholds, zones, source, logic, `p_ref`, generation, state;
- `ACTIVE CHANNEL` section: width, step, position, drawdown, liquidation,
  slope, `p`, centrality, overlaps, targets and deny reasons;
- effective zone summary and per-side own/source/logic/final availability;
- source status (`source_ok`, `source_unavailable`, `source_stale`, or no
  source);
- `BUILDING CANDIDATE` section: own width, step, drawdown, liquidation,
  slope, position and rejection reason;
- PNL chart with high/low price lines;
- `Reset` button that stops the analyst, clears channels/parameters/prices,
  resets generation and `p_ref`, and restarts the bot if it was running.

## 12. Configuration

| Key | Meaning |
|---|---|
| `collector_bot_id` | collector used through the exchange |
| `leverage` | PNL normalization leverage |
| `averaging_strategy` | `equal` / `sum_prev` / `double` / `triple` |
| `max_averaging_count` | grid levels |
| `breakeven_pnl` | minimum acceptable side target |
| `beta_tf` | slope multiplier β_tf in side targets; default `1.0`, range `0..10`, step `0.1` |
| `channel_type` | `ZigZag` / `Regression` |
| `breakout_share` | breakout threshold as a fraction of `W` |
| `min_series_length` | candles required for acceptance |
| `center_shift_limit` | centrality/shift parameter |
| `stale_candles` | stale window |
| `edge_dead_zone` | edge dead zone, default `0.10`, range `0..0.4` |
| `long_zone_upper` | long upper bound, default `0.70`, range `0..0.7` |
| `short_zone_lower` | short lower bound, default `0.30`, range `0.3..1` |
| `side_source_bot_id` | optional other analyst id |
| `side_logic_long` | `and` / `or` / `not` / `xor` |
| `side_logic_short` | `and` / `or` / `not` / `xor` |
| `poll_interval_sec` | optional poll override |
| `history_limit` | price history limit |
| `history_trim_share` | history trim share |

## 13. Statuses and diagnostics

The card exposes the last status, reason, generation, active/building id,
`p_ref`, `stale` and `channel_valid`. A denied side shows its exact
`deny_reason`; the grid form shows the same reason during prefill.

Source statuses:

- `source_ok` - source was read and logic was applied;
- `source_unavailable` - no source response or source handle failure;
- `source_stale` - source response carried `stale=true`;
- no source - `source_status=none`.

The module never changes the grid configuration by itself. It only publishes
data; the grid decides whether and when to apply it.
