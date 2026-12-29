# Market maker

A passive, inventory-aware market maker for the Predictions Cup. It earns the bid-ask spread by
resting quotes just inside the best prices on a few liquid, wide-spread markets, and controls risk
by shifting and shrinking quotes as inventory builds. It does **not** predict election outcomes.

**Shadow mode is the default:** quotes are computed and fills are simulated from the live trade
tape, and nothing is sent. Live mode needs `--live`.

## Running it

From `predictions-cup/market_maker`:

```bash
python3 -m mm run                      # SHADOW: no orders (default)
python3 -m mm run --live               # LIVE: real quotes (arb engine must be stopped)

# background, surviving terminal close, Mac kept awake:
nohup caffeinate -i python3 -u -m mm run --live >> data/mm.out 2>&1 &

python3 -m mm status                   # latest state in the terminal
python3 -m mm books                    # rebuild MM positions + cash from exchange fills (no trading)
python3 -m mm kill                     # KILL file: cancel all quotes and stop within ~1 s
python3 -m mm unkill                   # remove the KILL file before the next live start
kill -TERM $(pgrep -f -- "-m mm run --live$")   # graceful stop: cancels quotes, exits

python3 -m pytest -q                   # tests
```

**Dashboard:** run `python3 -m arb dashboard` from `arb_engine/`, open http://127.0.0.1:8765, and
choose the **Market maker** tab (or go to `#mm`). It shows status, P&L (spread vs inventory), every
quoted leg (book, fair value, our quotes, width, volatility, inventory meter, markouts, flags), a
30-minute price/quote/inventory chart per leg, recent fills and events. It reads
`data/mm_state.json`, which the engine writes every 2 s.

The env file `predictions-cup/.env` holds only the API key and base URL. Every parameter is in
[mm/config.py](mm/config.py).

## The algorithm

### 1. Market selection (every 5 min)
From rolling stats over the last hour, taken from the live feed (and seeded from a recorded-market
database at `data/market.sqlite` if one is present), keep the top **5 legs**, at most one per race,
that pass all of these:

| Filter | Default |
|---|---|
| Market spread right now | ≥ 3 ticks (0.015) |
| Time with spread ≥ 3 ticks | ≥ 50% |
| Flow | ≥ 1,000 shares/h and ≥ 200 notional/h |
| Price jumps (≥ 3-tick mid moves) | ≤ 20 / h |
| Mid price | 0.05 – 0.95 |
| Race | no positions held before start (e.g. arb sets), so the strategies never mix |

Score = notional/h × %wide ÷ (1 + jumps/h). Legs where we still hold inventory stay managed
(reduce-only) even after they drop out of the top 5.

### 2. Fair value
The **micro-price** of the book with our own orders removed:
`(bid × ask_size + ask × bid_size) / (bid_size + ask_size)`.
In a two-party race, if fair(D) and 1 − fair(R) disagree by more than 2 ticks, the race is not
quoted: one side knows something, or a third candidate matters.

### 3. Quote prices
1. Start one tick inside each best price: `bid = best_bid + 1`, `ask = best_ask − 1`.
2. Never cross fair value: if improving would, **join** the best price instead.
3. **Width floor:** `max(2 ticks, ceil(1.0 × volatility over 5 min, in ticks))`, capped at 8. If
   below the floor, undo the improvement on the side closer to fair. If even joining both sides is
   too narrow, don't quote.
4. **Inventory skew:** shift both quotes by `−round(inventory / 50)` ticks (long → lower, short →
   higher). The width is unchanged, and quotes are capped so they never cross the book.

| Market spread | Our spread |
|---|---|
| ≤ 2 ticks | not quoted |
| 3 ticks | 2 (improve one side) |
| 4 ticks | 2 (improve both) |
| 7 ticks | 5 |
| volatile leg (floor 5) | ≥ 5 |

### 3b. Avellaneda–Stoikov model (optional: `quote_model = "as"`; not the default)
Replaces the "improve one tick + linear skew" prices in section 3; everything else is unchanged.
```
reservation  r = s − q·γ·σ²·τ                       (s = micro-price, q = inventory in 20-share lots)
spread       δ = γ·σ²·τ + (2/γ)·ln(1 + γ/k)
quotes       bid = floor_tick(r − δ/2),  ask = ceil_tick(r + δ/2)   (≥ 2 ticks apart)
```
| Input | How it's set |
|---|---|
| σ² | per-leg variance of mid changes (10 s steps, last 15 min), per second, floored |
| k | per leg, `1 / mean |trade − mid|` over the last hour (clamped 40–600; default 150 until 10 trades) |
| τ | rolling 30-min horizon (settlement is a month away) |
| γ | 12 per lot: about 1 tick of reservation shift per 20 shares at typical volatility |

- **Closing positions:** the inventory-reducing side may cross the book by up to 1 tick (sell into
  the bid when long). With ≥ half a lot held, it is never quoted behind the market's best price on
  its side. The side that adds inventory never crosses.
- No "market spread ≥ 3 ticks" gate on quoting: A–S sets its own width (still used for *selection*).
- Toxic legs widen each side by 2 ticks instead of switching to join mode.
- Set `quote_model = "linear"` in `mm/config.py` to go back to the previous model.

### 3a. Fair-value model refinements (default: `quote_model = "linear"`)
- **Inventory:** skew 1 tick per 20 shares. With ≥ 10 shares held, the reducing side sits at the
  touch (joins the best price) but **never crosses**. A position younger than 2 min is not exited
  below its entry price, unless inventory is near its limit.
- **Narrow spreads:** if the market is too tight to make markets but we hold inventory, the exit
  side still rests at the touch.
- **Adverse selection** (`mm/adverse.py`): each side steps back from the touch, one tick per warning
  sign, capped at 3:
  - our fills on that side lost money 60 s later
  - the top of the book is heavily one-sided
  - the last 30 s of trades were one-way (≥ 100 shares, 80/20)
  - we were just filled on that side
- **Selection discipline:** no new markets while ≥ 6 legs hold inventory; a selected market is kept
  ≥ 30 min while it still qualifies.

### 4. Quote sizes (size management, `mm/sizing.py`)
Bigger quotes where a market is wide, deep and active: `score = depth × flow × width`
(depth: best-level size / 2,000; flow: shares/h / 20,000; width: (spread − 2) / 3 ticks), and
`size = min(base × (1 + 4·score), 10% of best-level size, 100)`. No scale-up while adverse-selection
signals are active or the spread is under 3 ticks. Inventory limit, skew unit, exit threshold and
race-loss cap scale with the size multiplier, capped at 3×.

Previous base sizing:
`base = clamp(10% of typical best-level size, 5, 20)`, then the side that would add to inventory
shrinks linearly to 0 at ±200 shares. Each side is also cut so a full fill keeps the race's
worst-outcome loss within 30, and all resting quotes together stay within 2,000 SUSQies of capital.

### 5. Orders (per leg, let quotes rest)
The exchange places batch orders **one at a time, about 3–7 s each**, so a 4-quote batch takes
~30 s to land. Tearing everything down on every update left quotes up for only seconds.
Quotes are therefore managed per leg:
- **Only changed legs are touched**: `cancel-all {exchangeId}` for each changed leg (1 write each),
  then one batch with only those legs' new quotes (1 write). Other legs keep resting.
- **A safe quote rests at least 30 s**, and is then replaced only if its price is ≥ 2 ticks off
  what we'd quote now, its size is > 25% off, or it is within 20 s of expiring.
- **Replaced immediately, ignoring timers:**
  - a side that must come down (inventory limit, reduce-only, leg pulled or deselected)
  - an **unsafe** quote, meaning one now on the wrong side of fair value *and* more aggressive than
    we'd quote today. Deliberate inventory skew doesn't count.
- The 10 s gap between updates counts from when the previous update **finished**.
- **Every quote expires 120 s after it is sent** (dead-man switch), allowing for slow placement.
- Emergency stops (KILL, loss stop, unknown order state) still use one tournament-wide `cancel-all`.

### 6. Risk rules
| Trigger | Action |
|---|---|
| Mid moves ≥ 3 ticks within 10 s | Pull that leg, cool off 60 s |
| Feed reconnecting or resync pending | Don't quote that leg until fresh |
| ≥ 3 fills losing money 60 s later, within 10 min | Join instead of improve for 30 min |
| After ≥ 30 fills, average 60 s markout < 0 | Drop the leg |
| \|inventory\| > 75% of max for 5 min | Quote only the reducing side |
| At max inventory, or race loss cap, for 10 min | Cross the spread to halve the position |
| Total P&L ≤ −100 | Cancel everything and stop |
| `KILL` file | Cancel everything and stop |

### 7. Fills, inventory and P&L (exchange-verified)
- **Live:** fills arrive on the private `user:{profile_id}` channel (`account_batch.fills`) and are
  matched to our quotes by `orderId`. A quote can fill *while its slow batch is still being placed*,
  before we know its id. Those fills are **held** and booked once the batch confirms (up to 10 min).
- **Every 60 s the books are rebuilt from the exchange's own fill history**
  (`/tournaments/{slug}/portfolio/fills`). Positions *and cash* are reset to the rebuilt values, so
  a missed message can never create a fake profit. Which fills are ours:
  - **never** an order found in the arb engine's ledger (executions, dashboard square-offs and
    unwinds) or the value bettor's ledger: they trade the same legs
  - our saved order ids
  - before ids were saved: fills on legs we quoted since `mm_epoch`
  - orphans (an abandoned batch can create orders we never learn the id of): an unknown order on
    a leg where we placed a live order within `orphan_window_s` (10 min) before the fill
  - The fill history is **cached locally** (`fill_cache` in `data/mm.sqlite`). The first sync pages
    each quoted leg's fills (`?exchangeId=`); later syncs read only the newest page or two, so a
    rebuild takes seconds however much the other strategies trade.
  - A fill's sign shows the outcome side (+YES / −NO), not buy or sell. Direction comes from the
    order: our bid (buy YES) adds shares, our ask (sell YES, which the exchange may record as
    "buy NO") removes them.
- At start, our earlier positions are recognised as ours and managed. Only positions belonging to
  other strategies exclude a race.
- **Stopping sweeps for orphans:** cancel-all, wait for any batch still being placed, cancel-all
  again, and confirm 0 open orders (repeated up to 3 times).
- **Shadow:** a trade at or through our price on the tape fills us first, since our quote is the
  best price. This is optimistic: real queues and our own market impact are not modelled.
- Inventory is tracked in YES-equivalent shares. Selling YES you don't hold is the same as buying NO
  here. **Spread P&L** = edge vs fair value at fill time; **inventory P&L** = everything else.

### 8. How it adds up with the site
One account holds both strategies. The dashboard splits it using the market maker's rebuilt books:

`Site P&L = Arbitrage (account minus MM cash and positions) + Market maker`, both at the site's
prices. The arb tab's realized, unrealized and locked figures exclude market-maker trades, and MM
positions are no longer shown there as "directional". Run `python3 -m mm books` after a session
to refresh the split.

## Before going live
- **Stop the arb engine.** Live mode refuses to start while it runs, because the tournament-wide
  `cancel-all` would also cancel its orders, and manual orders placed on the site.
- Run **shadow for ~30 minutes** and check the dashboard: are the selected markets sensible, do the
  quotes sit where expected, do simulated fills show positive spread P&L?
- On the first live quote the engine checks your balance before and after, and records **whether
  resting quotes reserve cash**. That decides how much `max_capital` can be.

## Files

```
mm/config.py     all parameters
mm/stats.py      rolling flow/spread/volatility stats, recorder bootstrap, market selection
mm/quoting.py    fair value, width floor, prices, skew, sizes (pure, in ticks)
mm/inventory.py  positions, cash, P&L, race worst case, markouts
mm/orders.py     order manager: cancel-all + batch, expiry, pulls, shadow fills
mm/engine.py     feeds, loops, risk rules, reconciliation, dashboard state
mm/feed.py       realtime WebSocket feed (Supabase Realtime / Phoenix protocol)
mm/rtbooks.py    versioned order-book store and revision / gap rules for the feed
mm/markets.py    our markets, one row per exchange, grouped by race
mm/ledger.py     SQLite ledger (data/mm.sqlite): quotes, fills, P&L, events
mm/__main__.py   CLI
```

Reuses `arb_engine/arb` (API client, tournament lookup, order-book helpers).
