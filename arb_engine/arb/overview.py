"""Combined view helpers: which holdings are directional bets, and what squaring them off would do.

Directional shares (not hedged by an arbitrage set), per race:
  - every YES share
  - NO shares beyond the race's complete sets, where sets = min NO shares across ALL the race's
    legs (a leg we don't hold counts as 0)
  - market-maker positions are always directional (its inventory)

Exit preview for selling `qty` shares of one side:
  ladder  = the book's bids in that side's own terms (YES: YES bids; NO: 1 - YES asks)
  best    = walk the ladder until qty is filled -> fill qty, average price, worst price, proceeds
  limit   = only levels priced >= the limit fill now; the rest would rest on the book
  P&L     = proceeds - filled qty x average entry cost (all in the side's own price terms)
"""
from __future__ import annotations

import math
from collections import defaultdict

from .detector import sell_ladder
from .models import ExchangeBook

TICK = 0.005


def directional_legs(positions: list[dict], markets: dict[str, dict], mm_owned: set[str]) -> list[dict]:
    """positions: API rows; markets: exchange -> {group_id, party, race, ...}."""
    legs_in_group: dict[str, list[str]] = defaultdict(list)
    for ex, meta in markets.items():
        legs_in_group[meta["group_id"]].append(ex)
    held: dict[str, dict] = {str(p["exchangeId"]): p for p in positions if float(p["quantity"])}

    out = []
    groups = defaultdict(list)
    for ex, p in held.items():
        groups[markets.get(ex, {}).get("group_id", f"ex:{ex}")].append(ex)
    for group, exs in groups.items():
        all_legs = legs_in_group.get(group) or exs
        no_qty = {ex: max(0, -int(round(float(held[ex]["quantity"])))) if ex in held else 0 for ex in all_legs}
        sets = min(no_qty.values()) if len(all_legs) >= 2 else 0
        for ex in exs:
            p = held[ex]
            qty = int(round(float(p["quantity"])))
            mm = ex in mm_owned
            if qty > 0:
                side, dir_qty = "yes", qty
            else:
                side, dir_qty = "no", (-qty if mm else -qty - sets)
            if dir_qty <= 0:
                continue
            total = abs(qty)
            avg = float(p.get("avgCost") or 0.0)
            mark = float(p.get("marketValue") or 0.0) / total if total else 0.0
            meta = markets.get(ex, {})
            out.append({
                "exchange_id": ex, "market_id": meta.get("market_id"), "group_id": group,
                "race": meta.get("race") or p.get("marketTitle"), "party": meta.get("party", "?"),
                "strategy": "market maker" if mm else "arbitrage leftover",
                "side": side, "qty": dir_qty, "held": total, "sets": 0 if mm else sets,
                "avg_cost": round(avg, 4), "mark": round(mark, 4),
                "cost": round(dir_qty * avg, 4), "value": round(dir_qty * mark, 4),
                "unrealized": round(dir_qty * (mark - avg), 4),
            })
    out.sort(key=lambda r: r["unrealized"])
    return out


def exit_preview(book: ExchangeBook, side: str, qty: int, avg_cost: float,
                 limit: float | None = None) -> dict:
    """What selling `qty` `side` shares would do right now (at best, or no worse than `limit`)."""
    ladder = sell_ladder(book, side)
    filled, proceeds, worst = 0, 0.0, None
    for level in ladder:
        if filled >= qty:
            break
        if limit is not None and level.price < limit - 1e-9:
            break
        take = min(int(math.floor(level.qty + 1e-9)), qty - filled)
        if take <= 0:
            continue
        filled += take
        proceeds += take * level.price
        worst = level.price
    avg_exit = proceeds / filled if filled else None
    result = {
        "side": side, "qty": qty, "best_price": ladder[0].price if ladder else None,
        "fill_now": filled, "avg_exit": round(avg_exit, 4) if avg_exit is not None else None,
        "worst_price": worst, "proceeds_now": round(proceeds, 4),
        "pnl_now": round(proceeds - filled * avg_cost, 4) if filled else 0.0,
        "resting_qty": qty - filled, "limit": limit,
    }
    if limit is not None:
        result["pnl_if_all_at_limit"] = round(qty * (limit - avg_cost), 4)
        # Remaining shares would rest at the limit; total if they all fill there:
        result["pnl_if_rest_fills"] = round(result["pnl_now"] + (qty - filled) * (limit - avg_cost), 4)
    return result


def valid_price(price: float) -> bool:
    ticks = price / TICK
    return 0.005 - 1e-9 <= price <= 0.995 + 1e-9 and abs(ticks - round(ticks)) < 1e-6
