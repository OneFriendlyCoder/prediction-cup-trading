# Predictions Cup trading system

Automated trading for SIG's **Predictions Cup** on the Super Market prediction-market platform
(tournament **Midterm Elections**, Oct 1 – Nov 4 2026, 100,000 SUSQies starting balance).

The repo has three strategies that share one account and one API key, plus a local web dashboard
to monitor and control them:

| Strategy | Folder | What it does |
|---|---|---|
| **Arbitrage engine** | `arb_engine/` | Buys complete "all-NO" sets across every party in a race when they cost less than they are guaranteed to pay. Locks a small, riskless profit held to settlement. |
| **Value bets** | `value_bet/` | Compares our prices with **Kalshi's** (de-vigged) probabilities and bets where our market is clearly mispriced. Quarter-Kelly sizing with risk caps. |
| **News bets** | `news_bet/` | An LLM (NVIDIA Nemotron) reads breaking news and trades the races it moves; also fades price spikes that no news explains. |
| **Market maker** | `market_maker/` | Quotes both sides of selected markets with the optimal prediction-market model of Feil & Nendel (2026), solved and calibrated per market. |
| **Dashboard** | `arb_engine/arb/dashboard.*` | One page for all strategies: P&L, positions, trades, square-off and unwind tools, pause buttons. |

Everything is Python 3.11, standard library only, plus `websockets` (market maker realtime feed).

---

## Setup

```bash
git clone <this repo> predictions-cup && cd predictions-cup
python3 -m pip install -r requirements.txt
cp .env.example .env          # then put your API key in .env
chmod 600 .env
```

`.env` holds **only** the API key and base URL. Every strategy parameter lives in code
(`*/config.py`), never in the env file.

```
SUPERMARKET_API_KEY=...
SUPERMARKET_BASE_URL=https://sig.thesuper.market/api/v1
```

Each strategy writes its ledger, state and logs to its own `data/` folder (git-ignored) and has
a `KILL` file switch (also git-ignored).

**API budget:** the key allows 100 reads and 30 writes per minute, shared by everything that runs.
Each component rate-limits itself, but running all of them plus the dashboard can hit 429s
(they back off and retry).

---

## 1. Running the strategies

All commands are run **from the strategy's own folder**.

### 1.1 Arbitrage engine (`arb_engine/`)

**Idea.** Every market is "Will party X win race R?". In a race with N parties, one NO share on
every party (a *set*) pays at least N − 1 at settlement, whoever wins. If the sum of the NO asks is
below N − 1 by at least `min_edge`, buying a set locks a profit.

**How it trades.** Scans every race every ~10 s using best bid/ask, then confirms against full order-book depth.
- **Leg-first:** it buys the cheapest leg alone first, then the rest for whatever that leg filled.
- **Repair:** if a later leg fails, it completes or unwinds the set within a loss cap.
- **Sizing:** at most 10 sets and 2% of cash per trade, keeping a 20% cash buffer.
- **Races unwound from the dashboard** are never re-bought.
- **Auto-unwind:** every 60 s it also checks the sets it holds and **sells sets whose bids pay more
  than holding them to settlement**. Rules:
  - each set sold must fetch at least the payout (legs − 1) **plus 1 point**, walking every leg's depth
  - it sends at most 70% of the depth that clears that price
  - the total gain over holding must be at least 0.50
  - orders are immediate-or-cancel, sent thinnest leg first
  - it is logged in the trade history as *Unwound (sold sets)*, with P&L = gain over holding

  Settings: `unwind_*` in `arb/config.py`. Use `--unwind-only` to run unwinds without buying new sets.

```bash
cd arb_engine
python3 -m arb check                 # key, tournament, balance, parameters
python3 -m arb groups                # every race group with live sums and edge (-v for legs)
python3 -m arb scan                  # paper loop: detect and log, never trade
python3 -m arb run --live --once     # one live cycle
nohup caffeinate -i python3 -u -m arb run --live --unwind-only >> data/engine.log 2>&1 &   # only auto-unwind, never buy
nohup caffeinate -i python3 -u -m arb run --live >> data/engine.log 2>&1 &   # live, in background
python3 -m arb report                # ledger summary
python3 -m arb kill                  # pause trading (also cancels all open orders on the account!)
python3 -m arb unkill                # resume
kill -TERM $(pgrep -f -- "-m arb run --live$")   # graceful stop
```

Parameters: `arb/config.py`. Details: [arb_engine/README.md](arb_engine/README.md).

**Unwinding sets (freeing capital)** is done from the dashboard (Arbitrage tab), not the engine. See
section 2.

### 1.2 Value bets (`value_bet/`)

**Idea.** Kalshi trades the same races with far more money and liquidity. When our market's price
is clearly away from Kalshi's probability, bet on the gap.

- **Fair value:** each Kalshi candidate's bid/ask mid, rescaled so the race sums to 1. Kalshi legs
  with a spread > 6 points or < 2,000 contracts traded are ignored. Anything is floored at 2% / capped
  at 98% likely (`tail_floor`).
- **Mapping:** all 237 of our markets are matched to Kalshi events. Races only listed as Governor–Senate
  combos (NH, KS) are summed from the combos; chamber control maps to `CONTROLS/CONTROLH-2026`.
- **Entry:** buy YES or NO when `fair − our price ≥ 4 points + half the Kalshi spread`. Shares
  available up to the limit fill now; any remainder rests for up to 10 minutes.
- **Size:** quarter Kelly, `0.25 × (q − c)/(1 − c) × bankroll`, capped by:
  - 5% of bankroll per race
  - 40% of bankroll across all value bets
  - a 15% limit on the difference between Democratic-leaning and Republican-leaning bets
  - keeping 20% of bankroll in cash
- **Exit:** sell when the bid reaches Kalshi fair + 1 point (the price caught up, or Kalshi moved
  against us). Otherwise hold to settlement.
- **Safety:**
  - it skips markets the market maker trades
  - it never buys the side that would offset another strategy's shares
  - it never re-buys a market you squared off by hand from the dashboard

Kalshi's public market data needs no API key. Polymarket is not used because it is blocked from India.

```bash
cd value_bet
python3 -m vb discover               # map our markets to Kalshi events (~2 min; auto every 6 h)
python3 -m vb scan                   # one look at current edges (simulated, nothing saved)
python3 -m vb run                    # SHADOW: orders simulated against the live book
nohup caffeinate -i python3 -u -m vb run --live >> data/vb.log 2>&1 &   # LIVE, in background
python3 -m vb status                 # P&L and positions
python3 -m vb kill / unkill          # pause / resume (positions kept)
kill -TERM $(pgrep -f -- "-m vb run --live$")   # graceful stop
```

Parameters: `vb/config.py`.

### 1.3 Market maker (`market_maker/`)

**Idea.** Earn the spread by quoting both sides of a few liquid, wide markets.
- **Selection:** markets are picked every 5 minutes from rolling spread, volume and jump statistics (see `mm/config.py`, "Market selection").
- **Quotes:** the optimal strategy of Feil & Nendel, *Optimal Market Making in Prediction Markets* (arXiv:2607.17991), in `mm/optimal.py`:
  - **Model:** prices are probabilities driven by log-odds. The market maker maximizes terminal wealth minus penalties on inventory while trading (γ = 0.004) and on inventory held at settlement (γ_T = 0.001).
  - **Solving:** the HJB equation is solved per market (implicit Euler, policy iteration, ~2–16 s).
  - **Calibration:** volatility σ and fill rates A, k are fitted from each market's price history and trade tape every hour.
  - **Quoting:** quotes are size Δ = 10, inventory is capped at Q = 100, and quotes never cross the book.
  - The previous models remain available: `quote_model = "linear"` (fair value) and `"as"` (Avellaneda–Stoikov).
- **Accounting:** positions and P&L are rebuilt from exchange fills every 60 s, counting only the market maker's own orders.

Needs `websockets`, `numpy` and `scipy`; on this machine run it with Anaconda's Python
(`/path/to/anaconda3/bin/python3`) in place of `python3` below.

```bash
cd market_maker
python3 -m mm run                    # SHADOW (default): no orders
nohup caffeinate -i python3 -u -m mm run --live >> data/mm.out 2>&1 &   # LIVE, in background
python3 -m mm status                 # latest state
python3 -m mm books                  # rebuild positions and cash from exchange fills
python3 -m mm kill                   # cancel all quotes and STOP (not a pause)
python3 -m mm unkill                 # clear the stop flag before the next start
kill -TERM $(pgrep -f -- "-m mm run --live$")    # graceful stop
```

> **Live market making refuses to start while the arb engine process is running.** It cancels
> orders with tournament-wide `cancel-all` (on start, errors and stop). That also cancels any
> *resting* value-bet buy or dashboard sell order; the value bettor notices and re-plans.

Parameters: `mm/config.py`. Details: [market_maker/README.md](market_maker/README.md).

### 1.4 News bets (`news_bet/`)

**Idea.** Trade fundamental news faster than this market reacts, and fade spikes that no news explains.
Built on Tsang & Yang (2026, arXiv:2603.03152): prices react to the *unanticipated* part of news, and a
move confirmed by the linked markets is fundamental, while an unconfirmed one is likely to reverse.
- **News:** Google News search rotating over all 117 races. A story is matched to a race by state + office. **NVIDIA Nemotron 3 Super** (`NVIDIA_API_KEY` in `.env`) then judges it and estimates new probabilities, in ~1 s. Rules: confidence ≥ 0.7, gap ≥ 5 pts, not already half priced in, no contradictory moves. Exits: target, −5 pt stop, 20 min stable, 4 h.
- **Fades:** a spike is ≥ 6 pts in 10 min with real volume and a calm price before. If the linked markets don't confirm it and no headline justifies it (per Nemotron), bet on reversal. Exits: 60% retrace target, −4 pt stop, 30 min stable, 2 h.
- **Risk:** 1/8 Kelly.
  - News: 1,000 per trade, 2,000 per race, 10,000 pool.
  - Fades: 500 per trade, 1,000 per race, 5,000 pool.
  - Shared: 5,000 party-lean limit, −1,000 daily loss stop, 500 cash floor.

```bash
cd news_bet
python3 -m nb run                    # SHADOW: decisions logged, no orders
nohup caffeinate -i python3 -u -m nb run --live >> data/nb.log 2>&1 &   # LIVE
python3 -m nb status                 # recent stories, verdicts, P&L
python3 -m nb kill / unkill          # pause / resume (stories still analysed while paused)
```

Note: Google News RSS's terms allow personal, non-commercial use; swap `nb/news.py:search()` for a
licensed news API if that matters. The dashboard's **News** tab shows every story, verdict and spike.

### 1.5 Tests

```bash
(cd arb_engine && python3 -m pytest -q)      # 87 tests
(cd value_bet && python3 -m pytest -q)       # 13 tests
(cd market_maker && python3 -m pytest -q)    # 75 tests (Anaconda python)
(cd news_bet && python3 -m pytest -q)        # 11 tests
```

---

## 2. Running the dashboard

```bash
cd arb_engine
nohup python3 -m arb dashboard --port 8765 >> data/dashboard.log 2>&1 &
open http://127.0.0.1:8765
```

- **Local only:** it binds to `127.0.0.1`.
- **Data:** it reads the strategies' state files and makes a few API reads of its own (account, books for previews).
- **Trading actions:** every action that trades sends a per-session token that is embedded in the page.
- **Tabs:** Overview, Arbitrage, Market maker, Value bets, News (`#overview`, `#arb`, `#mm`, `#vb`, `#nb`).
- **Status bars:** every tab starts with its engine's status bar.
  - Running / Paused / Stopped, mode, last activity.
  - **Pause / Resume** for the arb engine and value bets.
  - **Stop (cancel quotes)** for the market maker.

### Overview

![Overview](docs/screenshots/overview.png)

- **Headline numbers:** total P&L, account value, cash, realized and unrealized P&L (as the site shows them), and arb locked profit.
- **P&L by strategy:** Arbitrage + Value bets + Market maker add up exactly to the account at site prices.
- **Directional positions:** every share not covered by a complete arb set, tagged *arbitrage leftover*, *value bet* or *market maker*, with:
  - current P&L, best exit price, and P&L if squared off now
  - a **Square off…** dialog: best price or your own limit, live preview, *execute*
- **Open orders**, each with **Cancel**.

### Arbitrage

![Arbitrage](docs/screenshots/arbitrage.png)

- Locked / realized / unrealized P&L, guaranteed payout, capital in sets.
- **Free up capital: unwind arbitrage sets.** For every race:
  - sets, cost per set, payout, capital, locked return
  - live set bid and ask, gap to break-even
  - P&L if sold now at the bids or at mid
- **Unwind…** dialog, using the full order-book depth on every leg:
  - **Sell now at best bids**: shows capital freed, P&L vs cost and P&L vs holding.
  - **Sell now, set price ≥ X**
  - **Wait: sell when set price ≥ X**: a background watcher sells whole sets, thinnest leg first, whenever the bids add up to X (default X = your cost, i.e. break-even).
- Arb trade history (each attempt with its orders), cumulative locked-P&L chart, engine log, reconciliation notes.

### Value bets

![Value bets](docs/screenshots/value_bets.png)

- **Positions:** for each position:
  - shares, price paid, cost
  - best bid/ask for your side
  - Kalshi probability (and the 2%-floored value the model uses), edge left
  - P&L at bid and at Kalshi fair
  - P&L **if it settles YES / NO**
  - links to the Kalshi market
  - **Trades** and **Square off…** buttons. A square-off can block the bot from re-buying that market (undo with *allow again*).
- **Trades:** every order with filled quantity, limit, average price, cash, Kalshi fair and edge at the time, bid / Kalshi fair / P&L now.
- **Edges right now:** every mapped market's Kalshi fair, spread, volume, our bid/ask, YES/NO edge, required edge, and the bot's decision with its reason.

### Market maker

![Market maker](docs/screenshots/market_maker.png)

- **Status and P&L:** status banner (mode, model, cash probe), P&L split into spread vs inventory and realized vs unrealized.
- **Quoted markets:** book, fair value, our quotes, width, inventory meter, markouts, sizing and adverse-selection flags.
- **History:** a 30-minute price / quote / inventory chart per market, recent fills with markouts, and events.

---

## Repository layout

```
.env.example            API key + base URL template (copy to .env)
requirements.txt
docs/screenshots/       dashboard screenshots used above
arb_engine/arb/         arbitrage engine + shared API client + dashboard (dashboard.py/.html,
                        overview.py: directional legs & exit previews, unwind.py: set unwinding)
value_bet/vb/           Kalshi client, market mapping & fair value, strategy rules, engine, ledger
market_maker/mm/        quoting, sizing, adverse selection, inventory, orders, accounting,
                        realtime feed (feed.py, rtbooks.py), engine
*/tests/                unit tests per package
```

Git-ignored runtime files: `.env`, `*/data/` (ledgers, state JSON, logs, Kalshi mapping, unwind
watches), `*/KILL`.

---

## To-dos

1. ~~**Automate arb squaring off**~~: done. The arb engine auto-unwinds sets whose bids beat holding
   them to settlement (see 1.1).
2. **Understand the value bets' position sizing and profit making** (when orders close, how Kelly and
   the caps interact), and improve it: cancel/reprice resting buys as soon as Kalshi moves, trim toward
   the Kelly target when the edge shrinks.
3. **Risk management of value bets**: correlated outcomes (national swing), loss limits, exits on
   large adverse Kalshi moves, long-shot tail risk (each NO on a long shot risks ~10× its gain).
4. **Fundamental-volatility strategy**: capture the price impact of news and take directional bets,
   and account for its effect on the value bets.
5. *(Optional)* **Second fair-value source for value bets**: the gap between our prices and Kalshi's
   is often large; blend Kalshi with other sources (e.g. a weighted average) for a more robust fair value.
