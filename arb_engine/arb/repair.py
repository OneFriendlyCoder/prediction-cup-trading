"""Fixing an unbalanced arb: some legs filled more than others.

multi-leg orders are all-or-nothing for PLACEMENT, not for FILLS. If the book moved,
some legs may fill fully while others only partly fill (and are then cancelled).
Complete sets are risk-free; the extra shares on the fuller legs are open exposure.

Two fixes are priced against the current book:
  complete: buy the missing shares on the short legs, up to the fullest leg
  unwind:   sell the extra shares on the full legs, down to the shortest leg
The better one is chosen if its total P&L for the whole arb stays above -loss_cap.
Otherwise the plan is "hold": leave the exposure in place and alert a human.
"""
from __future__ import annotations

from dataclasses import dataclass

from .detector import buy_ladder, sell_ladder, walk_single
from .models import GroupBook, LegPlan, payout_per_set, to_tick


@dataclass(frozen=True)
class LegFill:
    exchange_id: str
    side: str
    order_id: str | None
    filled: int
    avg_price: float   # side-relative price per share


@dataclass(frozen=True)
class RepairPlan:
    action: str                      # none | complete | unwind | hold
    orders: tuple[LegPlan, ...]
    expected_pnl: float | None       # expected P&L of the whole arb after the fix
    reason: str


def spent(fills: list[LegFill]) -> float:
    return sum(fill.filled * fill.avg_price for fill in fills)


def plan_repair(
    fills: list[LegFill], kind: str, book: GroupBook, loss_cap: float
) -> RepairPlan:
    payout = payout_per_set(kind, len(fills))
    quantities = [fill.filled for fill in fills]
    low, high = min(quantities), max(quantities)
    cash_out = spent(fills)

    if low == high:
        return RepairPlan("none", (), high * payout - cash_out, "balanced")

    candidates: list[tuple[str, float, tuple[LegPlan, ...]]] = []

    complete_orders: list[LegPlan] = []
    complete_cost = 0.0
    feasible = True
    for fill in fills:
        need = high - fill.filled
        if need <= 0:
            continue
        exchange_book = book.exchanges.get(fill.exchange_id)
        ladder = buy_ladder(exchange_book, fill.side) if exchange_book else []
        got, value, worst = walk_single(ladder, need)
        if got < need or worst is None:
            feasible = False
            break
        complete_orders.append(
            LegPlan(fill.exchange_id, fill.side, "buy", to_tick(worst), need, round(value, 6))
        )
        complete_cost += value
    if feasible:
        candidates.append(
            ("complete", high * payout - cash_out - complete_cost, tuple(complete_orders))
        )

    unwind_orders: list[LegPlan] = []
    unwind_proceeds = 0.0
    feasible = True
    for fill in fills:
        excess = fill.filled - low
        if excess <= 0:
            continue
        exchange_book = book.exchanges.get(fill.exchange_id)
        ladder = sell_ladder(exchange_book, fill.side) if exchange_book else []
        got, value, worst = walk_single(ladder, excess)
        if got < excess or worst is None:
            feasible = False
            break
        unwind_orders.append(
            LegPlan(fill.exchange_id, fill.side, "sell", to_tick(worst), excess, round(value, 6))
        )
        unwind_proceeds += value
    if feasible:
        candidates.append(
            ("unwind", low * payout - cash_out + unwind_proceeds, tuple(unwind_orders))
        )

    if not candidates:
        return RepairPlan("hold", (), None, "no liquidity to complete or unwind")
    action, pnl, orders = max(candidates, key=lambda candidate: candidate[1])
    if pnl < -loss_cap:
        return RepairPlan(
            "hold", (), round(pnl, 6), f"best fix ({action}) loses {-pnl:.2f} > cap {loss_cap:.2f}"
        )
    return RepairPlan(action, orders, round(pnl, 6), f"{action} chosen")


def apply_repair_fills(fills: list[LegFill], repair_fills: list[LegFill], actions: dict[str, str]) -> list[LegFill]:
    """Net repair fills into the original per-leg fills (buys add shares, sells remove)."""
    by_exchange = {fill.exchange_id: fill for fill in repair_fills}
    merged = []
    for fill in fills:
        extra = by_exchange.get(fill.exchange_id)
        if extra is None or extra.filled == 0:
            merged.append(fill)
            continue
        if actions.get(fill.exchange_id) == "sell":
            merged.append(
                LegFill(fill.exchange_id, fill.side, fill.order_id, fill.filled - extra.filled, fill.avg_price)
            )
        else:
            total = fill.filled + extra.filled
            avg = (fill.filled * fill.avg_price + extra.filled * extra.avg_price) / total
            merged.append(LegFill(fill.exchange_id, fill.side, fill.order_id, total, avg))
    return merged
