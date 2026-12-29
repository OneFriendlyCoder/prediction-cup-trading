"""Entry, sizing and exit rules (pure functions, all prices in the bought side's own terms).

Entry   q     = fair probability of the side (YES: fair, NO: 1 - fair), with fair clamped to
                [tail_floor, 1 - tail_floor] so we never bet on "can't happen"
        need  = min_edge + Kalshi spread / 2
        edge  = q - best price we can buy at;   enter only if edge >= need
        limit = q - need (rounded down to the tick): buy everything offered at or below it,
                the rest rests at the limit for rest_s

Size    kelly = (q - limit) / (1 - limit)                 full-Kelly fraction of bankroll
        target cost = kelly_fraction x kelly x bankroll, then capped by
          - race cap   max_race_fraction  x bankroll - cost already in the race
          - total cap  max_total_fraction x bankroll - cost of all value bets
          - party tilt |cost on D - cost on R| stays <= max_party_tilt_fraction x bankroll
          - cash       cash - cash_reserve_fraction x bankroll

Exit    sell what bids pay >= q + exit_edge: the price has caught up with (or passed) fair,
        either because our market moved or because Kalshi moved against us.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

from arb.detector import buy_ladder, sell_ladder
from arb.models import ExchangeBook

TICK = 0.005


def floor_tick(p: float) -> float:
    return round(math.floor(p / TICK + 1e-9) * TICK, 3)


def ceil_tick(p: float) -> float:
    return round(math.ceil(p / TICK - 1e-9) * TICK, 3)


def clamp(p: float, floor: float) -> float:
    return min(1.0 - floor, max(floor, p))


def side_prob(fair_yes: float, side: str) -> float:
    return fair_yes if side == "yes" else 1.0 - fair_yes


def lean(party: str, side: str) -> str | None:
    """Which party a bet roots for: YES on D or NO on R -> "D"; independents -> None."""
    if party not in ("D", "R"):
        return None
    if side == "yes":
        return party
    return "R" if party == "D" else "D"


def top_edges(fair_yes: float, spread: float, bid: float | None, ask: float | None, cfg) -> dict:
    """Quick screen on top of book (YES-terms bid/ask)."""
    p = clamp(fair_yes, cfg.tail_floor)
    need = cfg.min_edge + spread / 2
    yes = (p - ask) if ask is not None else None
    no = ((1 - p) - (1 - bid)) if bid is not None else None
    return {"yes": yes, "no": no, "need": need}


@dataclass
class Entry:
    side: str
    q: float            # side probability
    best: float         # best price to buy the side now
    edge: float         # q - best
    need: float
    limit: float
    avail: int          # shares offered at or below the limit


def entry_signal(book: ExchangeBook, fair_yes: float, spread: float, cfg) -> Entry | None:
    p = clamp(fair_yes, cfg.tail_floor)
    need = cfg.min_edge + spread / 2
    for side in ("yes", "no"):
        ladder = buy_ladder(book, side)
        if not ladder:
            continue
        q = side_prob(p, side)
        best = ladder[0].price
        if q - best < need - 1e-9:
            continue
        limit = min(floor_tick(q - need), cfg.max_price)
        if limit < best - 1e-9:
            continue
        avail = sum(int(l.qty) for l in ladder if l.price <= limit + 1e-9)
        return Entry(side, round(q, 5), best, round(q - best, 5), round(need, 5), limit, avail)
    return None


def kelly(q: float, price: float) -> float:
    return max(0.0, (q - price) / (1.0 - price)) if price < 1 else 0.0


@dataclass
class Exposure:
    race_cost: dict[str, float] = field(default_factory=dict)
    leg_cost: dict[tuple[str, str], float] = field(default_factory=dict)   # (exchange, side)
    total: float = 0.0
    tilt: float = 0.0          # cost rooting for D - cost rooting for R

    def add(self, race: str, exchange: str, side: str, party: str, cost: float) -> None:
        self.race_cost[race] = self.race_cost.get(race, 0.0) + cost
        self.leg_cost[(exchange, side)] = self.leg_cost.get((exchange, side), 0.0) + cost
        self.total += cost
        who = lean(party, side)
        self.tilt += cost if who == "D" else -cost if who == "R" else 0.0


def size_order(entry: Entry, bankroll: float, cash: float, exposure: Exposure,
               race: str, exchange: str, party: str, cfg) -> tuple[int, str]:
    f = cfg.kelly_fraction * kelly(entry.q, entry.limit)
    who = lean(party, entry.side)
    tilt_cap = cfg.max_party_tilt_fraction * bankroll
    rooms = {
        "kelly": f * bankroll - exposure.leg_cost.get((exchange, entry.side), 0.0),
        "race cap": cfg.max_race_fraction * bankroll - exposure.race_cost.get(race, 0.0),
        "total cap": cfg.max_total_fraction * bankroll - exposure.total,
        "cash reserve": cash - cfg.cash_reserve_fraction * bankroll,
        "party tilt": (tilt_cap - exposure.tilt) if who == "D"
                      else (tilt_cap + exposure.tilt) if who == "R" else float("inf"),
    }
    binding = min(rooms, key=lambda k: rooms[k])
    budget = rooms[binding]
    qty = int(math.floor(max(0.0, budget) / entry.limit)) if entry.limit > 0 else 0
    if qty < cfg.min_order_qty or qty * entry.limit < cfg.min_order_cost:
        return 0, f"no room: {binding} ({budget:,.2f} left)"
    return qty, f"sized by {binding}: {qty} @ {entry.limit} (Kelly {f:.3f} of bankroll)"


def exit_signal(book: ExchangeBook, fair_yes: float, side: str, held: int, cfg) -> tuple[int, float] | None:
    if not cfg.take_profit or held <= 0:
        return None
    q = side_prob(clamp(fair_yes, cfg.tail_floor), side)
    min_px = ceil_tick(q + cfg.exit_edge)
    if min_px > 0.995:
        return None
    qty = 0
    for level in sell_ladder(book, side):
        if level.price < min_px - 1e-9 or qty >= held:
            break
        qty += int(level.qty)
    qty = min(qty, held)
    return (qty, min_px) if qty >= 1 else None


def walk(ladder, qty: int, limit: float, buying: bool) -> tuple[int, float]:
    """Simulated immediate fill (shadow mode): shares and total cash at levels within the limit."""
    filled, cash = 0, 0.0
    for level in ladder:
        if filled >= qty:
            break
        if (buying and level.price > limit + 1e-9) or (not buying and level.price < limit - 1e-9):
            break
        take = min(int(level.qty), qty - filled)
        filled += take
        cash += take * level.price
    return filled, cash
