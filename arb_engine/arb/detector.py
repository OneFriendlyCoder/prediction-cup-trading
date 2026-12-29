"""Pure arbitrage detection: (group book, arb group) -> sized opportunities. No I/O.

A group is N separate binary markets on one race (one per party); at most one resolves YES.

  all_no:  buy 1 NO in every market at (1 - bid_i). Cost = N - sum(bid_i). Pays >= N - 1.
           Edge per set = sum(bid_i) - 1.
  all_yes: buy 1 YES in every market. Cost = sum(ask_i). Pays 1 only if a listed party wins
           (needs exhaustive). Edge per set = 1 - sum(ask_i).

Sizing walks every leg's book together, one price level at a time, and stops as soon as
the marginal set's edge falls below `min_edge`, or a quantity or cash cap is reached.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

from .models import (
    ALL_NO,
    ALL_YES,
    EPS,
    ArbGroup,
    ExchangeBook,
    GroupBook,
    LegPlan,
    Level,
    Opportunity,
    Quote,
    payout_per_set,
    side_for,
    to_tick,
)


def buy_ladder(book: ExchangeBook, side: str) -> list[Level]:
    """Side-relative prices to BUY `side` shares, cheapest first."""
    if side == "yes":
        return list(book.asks)
    # Buying NO matches resting YES bids: NO price = 1 - YES bid.
    return [Level(round(1.0 - level.price, 6), level.qty) for level in book.bids]


def sell_ladder(book: ExchangeBook, side: str) -> list[Level]:
    """Side-relative prices received when SELLING `side` shares, best first."""
    if side == "yes":
        return list(book.bids)
    # Selling NO matches resting YES asks: NO bid = 1 - YES ask.
    return [Level(round(1.0 - level.price, 6), level.qty) for level in book.asks]


@dataclass(frozen=True)
class WalkResult:
    qty: int
    total_cost: float
    leg_costs: tuple[float, ...]
    worst_prices: tuple[float | None, ...]
    marginal_edge: float | None


def walk_sets(
    ladders: list[list[Level]],
    payout: float,
    min_edge: float,
    depth_fraction: float = 1.0,
    max_qty: int | None = None,
    max_cost: float | None = None,
) -> WalkResult:
    """Take whole sets (one share per leg) while each extra set earns at least min_edge."""
    n = len(ladders)
    scaled = [
        [(level.price, math.floor(level.qty * depth_fraction + EPS)) for level in ladder]
        for ladder in ladders
    ]
    idx = [0] * n
    remaining = [levels[0][1] if levels else 0 for levels in scaled]
    qty = 0
    total = 0.0
    leg_costs = [0.0] * n
    worst: list[float | None] = [None] * n
    last_edge: float | None = None

    while n > 0:
        for i in range(n):
            while idx[i] < len(scaled[i]) and remaining[i] <= 0:
                idx[i] += 1
                if idx[i] < len(scaled[i]):
                    remaining[i] = scaled[i][idx[i]][1]
        if any(idx[i] >= len(scaled[i]) for i in range(n)):
            break

        prices = [scaled[i][idx[i]][0] for i in range(n)]
        marginal = sum(prices)
        edge = payout - marginal
        if edge < min_edge - EPS:
            break

        step = min(remaining)
        if max_qty is not None:
            step = min(step, max_qty - qty)
        if max_cost is not None:
            step = min(step, math.floor((max_cost - total) / marginal + EPS))
        if step <= 0:
            break

        qty += step
        total += step * marginal
        for i in range(n):
            remaining[i] -= step
            leg_costs[i] += step * prices[i]
            worst[i] = prices[i]
        last_edge = edge

    return WalkResult(qty, total, tuple(leg_costs), tuple(worst), last_edge)


def walk_single(ladder: list[Level], qty: int) -> tuple[int, float, float | None]:
    """Fill up to `qty` shares down one ladder. Returns (filled, cash value, worst price)."""
    filled = 0
    value = 0.0
    worst: float | None = None
    for level in ladder:
        if filled >= qty:
            break
        take = min(math.floor(level.qty + EPS), qty - filled)
        if take <= 0:
            continue
        filled += take
        value += take * level.price
        worst = level.price
    return filled, value, worst


def top_of_book_edges(group: ArbGroup, quotes: dict[str, Quote]) -> dict[str, float | None]:
    """Edge per set at the best prices, per allowed kind (None if a leg has no quote)."""
    edges: dict[str, float | None] = {}
    leg_quotes = [quotes.get(exchange_id) for exchange_id in group.exchange_ids]
    for kind in group.allowed_kinds():
        if kind == ALL_NO:
            bids = [q.bid if q else None for q in leg_quotes]
            edges[kind] = None if None in bids else round(sum(bids) - 1.0, 6)
        else:
            asks = [q.ask if q else None for q in leg_quotes]
            edges[kind] = None if None in asks else round(1.0 - sum(asks), 6)
    return edges


def detect(
    book: GroupBook,
    group: ArbGroup,
    min_edge: float,
    depth_fraction: float = 1.0,
    max_qty: int | None = None,
    max_cost: float | None = None,
) -> list[Opportunity]:
    """Every allowed arbitrage in this group, each sized by walking the books."""
    opportunities: list[Opportunity] = []
    for kind in group.allowed_kinds():
        side = side_for(kind)
        ladders: list[list[Level]] = []
        for exchange_id in group.exchange_ids:
            exchange_book = book.exchanges.get(exchange_id)
            if exchange_book is None:
                ladders = []
                break
            ladders.append(buy_ladder(exchange_book, side))
        if len(ladders) < 2:
            continue

        payout = payout_per_set(kind, len(ladders))
        walk = walk_sets(ladders, payout, min_edge, depth_fraction, max_qty, max_cost)
        if walk.qty <= 0 or walk.marginal_edge is None:
            continue

        legs = tuple(
            LegPlan(
                exchange_id=exchange_id,
                side=side,
                action="buy",
                price=to_tick(worst_price),
                qty=walk.qty,
                expected_value=round(leg_cost, 6),
            )
            for exchange_id, worst_price, leg_cost in zip(
                group.exchange_ids, walk.worst_prices, walk.leg_costs
            )
            if worst_price is not None
        )
        total_payout = walk.qty * payout
        opportunities.append(
            Opportunity(
                group_id=group.group_id,
                kind=kind,
                qty=walk.qty,
                legs=legs,
                total_cost=round(walk.total_cost, 6),
                payout=total_payout,
                profit=round(total_payout - walk.total_cost, 6),
                marginal_edge=round(walk.marginal_edge, 6),
                book_version=book.version(),
            )
        )
    return opportunities


def best(opportunities: list[Opportunity]) -> Opportunity | None:
    return max(opportunities, key=lambda opp: opp.profit, default=None)


__all__ = [
    "ALL_NO",
    "ALL_YES",
    "best",
    "buy_ladder",
    "detect",
    "sell_ladder",
    "top_of_book_edges",
    "walk_sets",
    "walk_single",
]
