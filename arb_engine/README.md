# Cross-market arbitrage engine (race groups)

Every market in the Predictions Cup is a **binary** YES/NO market on one party winning one race.
A race is split across separate markets, one per party:

```
U.S. Senate Kansas   ->  "Will the Republican Party win the Kansas Senate?"   (exchange 100)
                         "Will the Democratic Party win the Kansas Senate?"   (exchange 101)
```

At most one party can win, so at most one market in a race group resolves YES.
That gives a risk-free trade whenever the separate books disagree.

## The idea

**all_no: buy NO in every market of the group** when the YES bids add up to more than 1.

```
Kansas Senate:  R YES bid 0.71,  D YES bid 0.30   ->  sum of bids = 1.01
buy NO on R at 1 - 0.71 = 0.29
buy NO on D at 1 - 0.30 = 0.70
cost per set = 0.99
outcome R wins   -> NO-D pays 1          -> payout 1
outcome D wins   -> NO-R pays 1          -> payout 1
neither (indep.) -> both pay             -> payout 2
=> at least +0.01 per set, whatever happens
```

For N parties: cost = N - sum(bids), guaranteed payout = N - 1, edge = sum(bids) - 1.
Mutual exclusivity is the only requirement, and it holds by construction for "Party Winner"
markets on the same race.

**all_yes: buy YES in every market** when the YES asks add up to less than 1. This pays 1 only
if a *listed* party wins, so it is **off by default**. An independent can win a seat, and a 50-50
Senate means neither party holds a "majority of seats", so both control markets resolve NO.
Enable it per group only after reading the rules: `Config.exhaustive_groups`.

The same logic covers the chamber-control markets ("Will the Democratic/Republican Party win
the U.S. Senate/House?"). They have no raceId, so they are grouped by the race name in the title.

## Pipeline

```
every 30 min  1. GROUPS   GET /markets (open)  ->  GET /markets/{id}/nodes for new markets
                          (cached in data/market_details.json)  ->  group by raceId+stageId
                          ->  validate: binary, distinct parties, same settlement date

every 10 s    2. CASH     GET /tournaments/{slug}                         (1 read)
              3. QUOTES   GET /exchanges/prices?ids=... (100 per call)    (~3 reads, all legs)
              4. SCREEN   top-of-book edge per group: sum(bids) - 1 >= min_edge ?
              5. BOOKS    GET /exchanges/{id}/orderbook for candidate legs only
              6. DETECT   walk all legs' books together, size the trade (pure)
              7. RISK     kill file, blocked group, cooldown, edge, profit, cash, max sets,
                          no own resting orders on any leg (GET /orders, 1 read)
              8. EXECUTE  POST /orders/multi-leg  (atomic placement, idempotent key)
              9. SETTLE   leg still resting -> cancel-all {exchangeId} -> read its fills
             10. REPAIR   uneven fills -> complete (buy missing) or unwind (sell extra),
                          whichever loses less, if within repair_loss_cap; else hold + block
             11. LEDGER   data/arb.sqlite
```

## Position sizing

```
sets      = min( depth limit, max_sets, cash limit )
depth     = sets the books support with every extra set earning >= min_edge,
            using only depth_fraction (70%) of each price level
cash      = floor( max_spend / cost per set )
max_spend = min( cash x max_fraction, cash x (1 - cash_buffer) )
```

Example at 100,000 SUSQies with the defaults: max_spend = 2,000. Take Kansas at 0.99 per set
with 100 shares on each best level: depth = 70, cash = 2,020, max_sets = 10, so **10 sets:
pay 9.90, receive >= 10.00 on Nov 4 (+0.10)**. Raise max_sets once the mechanics are verified.

## Parameters (`arb/config.py`, `Config` defaults)

| Parameter | Default | Meaning |
|---|---|---|
| `min_edge` | 0.01 | min edge per set on the last set taken |
| `min_profit` | 0 | min total expected profit per trade |
| `depth_fraction` | 0.7 | share of each visible level we plan to take |
| `max_sets` | 10 | max sets per trade (0 = no cap) |
| `max_fraction` | 0.02 | max share of cash per trade |
| `cash_buffer` | 0.20 | share of cash never spent |
| `repair_loss_cap` | 0.005 | max loss (share of cash) accepted to fix uneven fills |
| `cooldown_seconds` | 30 | wait before trading the same group again |
| `exhaustive_groups` | empty | group ids allowed to trade all_yes |
| `exclude_groups` / `exclude_markets` | empty | ignore these |
| `poll_seconds` | 10 | cycle interval |
| `book_depth` | 20 | levels per side read for candidates |

`../.env` holds only `SUPERMARKET_API_KEY` and `SUPERMARKET_BASE_URL`.

## Commands (from this folder)

```bash
python3 -m arb check                  # key, tournament, balance, parameters
python3 -m arb groups                 # every race group, live sum of bids/asks, edge; -v for legs
python3 -m arb scan                   # paper loop: detect + log, never trade
python3 -m arb scan --once            # one paper cycle
python3 -m arb report                 # ledger summary
python3 -m arb run --live --once      # one LIVE cycle
python3 -m arb run --live             # LIVE loop (buys sets and auto-unwinds sets that beat holding)
python3 -m arb run --live --unwind-only   # LIVE, only auto-unwind (never buys)
python3 -m arb kill / unkill          # emergency stop (cancels all open orders) / resume
python3 -m pytest -q
```

## Risks and assumptions

- **Cash is locked until settlement (Nov 4).** A +0.01 set ties up 0.99 for a month.
- **Refunds**: if a market resolves REFUND, that leg's payout differs. Check market rules.
- **Uneven fills**: placement is atomic, fills are not. Handled by the repair step.
- **Self-trade prevention**: groups with our own resting orders on a leg are skipped.
- **To confirm on the first live trade**: NO prices are sent in NO terms (1 - YES bid); `totalCost`
  is cash paid per leg; there are no fees; `avgFillPrice` on fills is YES-denominated. The code
  picks whichever reading is closer to the limit price.
