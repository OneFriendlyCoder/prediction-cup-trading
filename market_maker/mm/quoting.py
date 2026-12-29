"""Pure quoting logic, in integer ticks (1 tick = 0.005). The fair-value market maker:

  fair       micro-price of the book with our own orders removed
  width      our bid-ask width >= max(min_width_ticks, ceil(vol_k x volatility)), capped
  prices     the EXIT side (reduces inventory) improves the best price by 1 tick; the ENTRY side
             joins it (improving attracted informed flow). Never across fair; then widen back
             toward the market until the width floor holds
  inventory  shift both quotes by -round(inventory / skew_unit) ticks; with >= exit_priority_shares
             held, the reducing side sits at least at the touch (joins the best price)
  adverse    step each side back from the touch by the SideRisk ticks (markouts, book imbalance,
             one-way flow, just-filled cooldown)
  no-loss    for a young position (< min_hold_s), the exit is not priced below the entry
  narrow     if the market spread is too narrow to make markets, still post the reducing side
             at the touch when holding inventory
  never      cross the book: every quote is passive
  size       10% of typical best-level size, clamped to [5, 20], shrunk linearly by inventory
"""
from __future__ import annotations

import math

from dataclasses import dataclass

from .stats import ceil_ticks


def strip_own(levels: list[tuple[float, float]], own: dict[float, float]) -> list[tuple[float, float]]:
    """Remove our own resting size from a side of the book (so we never quote against ourselves)."""
    if not own:
        return list(levels)
    out = []
    for price, qty in levels:
        remaining = qty - own.get(round(price, 3), 0.0)
        if remaining > 1e-9:
            out.append((price, remaining))
    return out


def microprice(bids, asks) -> float | None:
    if not bids or not asks:
        return None
    (b, bq), (a, aq) = bids[0], asks[0]
    if bq + aq <= 0:
        return (a + b) / 2
    return (b * aq + a * bq) / (bq + aq)


def width_floor(vol_ticks: float, cfg) -> int:
    return max(cfg.min_width_ticks, min(cfg.max_width_ticks, ceil_ticks(cfg.vol_k * vol_ticks)))


@dataclass
class QuotePlan:
    bid: float | None = None
    bid_size: int = 0
    ask: float | None = None
    ask_size: int = 0
    fair: float | None = None
    best_bid: float | None = None
    best_ask: float | None = None
    width_ticks: int | None = None
    floor_ticks: int | None = None
    skew_ticks: int = 0
    reason: str = ""
    # Avellaneda-Stoikov diagnostics (None for the linear model)
    reservation: float | None = None
    as_half_spread_ticks: float | None = None
    sigma2: float | None = None
    k: float | None = None

    @property
    def active(self) -> bool:
        return (self.bid is not None and self.bid_size > 0) or (self.ask is not None and self.ask_size > 0)


def plan_quote(
    bids: list[tuple[float, float]],
    asks: list[tuple[float, float]],
    inventory: int,
    base_size: int,
    floor_ticks: int,
    cfg,
    mode: str = "improve",          # "improve" | "join"
    reduce_only: bool = False,
    risk=None,                      # adverse.SideRisk: per-side back-off ticks
    entry: float | None = None,     # average entry price of the open position (YES terms)
    hold_ok: bool = True,           # False while the position is young: don't exit below entry
) -> QuotePlan:
    plan = QuotePlan(floor_ticks=floor_ticks)
    fair = microprice(bids, asks)
    if fair is None:
        plan.reason = "one side of the book is empty"
        return plan
    bb, ba = cfg.ticks(bids[0][0]), cfg.ticks(asks[0][0])
    f = fair / cfg.tick
    plan.fair, plan.best_bid, plan.best_ask = round(fair, 4), cfg.price(bb), cfg.price(ba)
    base = max(cfg.min_quote_size, min(cfg.max_quote_size, int(base_size)))
    bid_back = getattr(risk, "bid_back", 0) if risk else 0
    ask_back = getattr(risk, "ask_back", 0) if risk else 0

    def no_loss(bid_t, ask_t):
        if entry is None or hold_ok:
            return bid_t, ask_t
        if inventory > 0 and ask_t is not None:
            ask_t = max(ask_t, math.ceil(entry / cfg.tick - 1e-9))      # sell no lower than entry
        if inventory < 0 and bid_t is not None:
            bid_t = min(bid_t, math.floor(entry / cfg.tick + 1e-9))     # buy back no higher than entry
        return bid_t, ask_t

    market_w = ba - bb
    if market_w < cfg.min_market_spread_ticks or market_w < floor_ticks:
        if inventory == 0:
            plan.reason = f"market spread {market_w} ticks < needed {max(cfg.min_market_spread_ticks, floor_ticks)}"
            return plan
        # Too narrow to make markets, but we hold inventory: rest the exit at the touch (passive).
        bid_t, ask_t = (None, ba) if inventory > 0 else (bb, None)
        bid_t, ask_t = no_loss(bid_t, ask_t)
        size = min(base, abs(inventory))
        if ask_t is not None:
            plan.ask, plan.ask_size = cfg.price(max(1, min(199, max(ask_t, bb + 1)))), size
        if bid_t is not None:
            plan.bid, plan.bid_size = cfg.price(max(1, min(199, min(bid_t, ba - 1)))), size
        plan.reason = f"narrow spread ({market_w}t): exit only, at the touch"
        return plan

    # Asymmetric: the EXIT side (reduces inventory) improves the best price; the ENTRY side
    # (adds inventory, or either side when flat) joins it. Join mode (toxic) never improves.
    bid_step = cfg.exit_improve_ticks if inventory < 0 else cfg.entry_improve_ticks
    ask_step = cfg.exit_improve_ticks if inventory > 0 else cfg.entry_improve_ticks
    if mode != "improve":
        bid_step = ask_step = 0
    bid, ask = bb + bid_step, ba - ask_step
    if bid >= f:                    # improving would buy above fair: join instead
        bid = bb
    if ask <= f:
        ask = ba
    bid_ok, ask_ok = bid < f, ask > f

    # Enforce the width floor by undoing improvements, the side closest to fair first.
    while bid_ok and ask_ok and ask - bid < floor_ticks:
        can_bid, can_ask = bid > bb, ask < ba
        if can_bid and (not can_ask or (f - bid) <= (ask - f)):
            bid -= 1
        elif can_ask:
            ask += 1
        else:
            break
    if bid_ok and ask_ok and ask - bid < floor_ticks:
        plan.reason = "cannot keep the width floor inside this spread"
        return plan

    # Inventory skew: long -> both quotes lower; short -> both higher.
    skew = -int(round(inventory / cfg.skew_unit_shares)) if cfg.skew_unit_shares else 0
    bid, ask = bid + skew, ask + skew
    plan.skew_ticks = skew

    # Adverse selection: step the risky side(s) back from the touch.
    bid, ask = bid - bid_back, ask + ask_back

    # Exit priority: with real inventory, the reducing side sits at least at the touch.
    if abs(inventory) >= cfg.exit_priority_shares:
        if inventory > 0:
            ask, ask_ok = min(ask, ba), True
        else:
            bid, bid_ok = max(bid, bb), True

    bid, ask = no_loss(bid, ask)

    # Never cross the book; keep bid < ask; stay on the grid.
    bid = min(bid, ba - 1)
    ask = max(ask, bb + 1)
    if ask <= bid:
        ask = bid + 1
    bid, ask = max(1, min(199, bid)), max(1, min(199, ask))

    # Sizes: liquidity-based base, shrunk by inventory on the side that would add to it.
    long_frac = max(inventory, 0) / cfg.max_inventory
    short_frac = max(-inventory, 0) / cfg.max_inventory
    bid_size = int(base * max(0.0, 1.0 - long_frac))
    ask_size = int(base * max(0.0, 1.0 - short_frac))
    if reduce_only:
        if inventory > 0:
            bid_size = 0
        elif inventory < 0:
            ask_size = 0
        else:
            bid_size = ask_size = 0

    if bid_ok and bid_size > 0:
        plan.bid, plan.bid_size = cfg.price(bid), bid_size
    if ask_ok and ask_size > 0:
        plan.ask, plan.ask_size = cfg.price(ask), ask_size
    if plan.bid is not None and plan.ask is not None:
        plan.width_ticks = ask - bid
    plan.reason = "ok" if plan.active else "no side to quote"
    return plan


def base_size_for(typical_best_qty: float, cfg) -> int:
    return max(cfg.min_quote_size, min(cfg.max_quote_size, int(cfg.liquidity_fraction * typical_best_qty)))
