"""Avellaneda-Stoikov quoting, adapted to binary prediction markets on a 0.005 tick grid.

Model (Avellaneda & Stoikov, 2008):
    reservation price   r = s - q * gamma * sigma^2 * tau
    optimal spread      delta = gamma * sigma^2 * tau + (2 / gamma) * ln(1 + gamma / k)
    quotes              bid = r - delta / 2,   ask = r + delta / 2

Adaptation:
  s       micro-price of the book with our own orders removed (probability units, 0..1)
  q       inventory in LOTS (lot_shares YES-equivalent shares), so gamma has sane units
  sigma^2 per-second variance of the mid, from mid changes sampled every sigma_step_s
          over sigma_window_s, floored so a quiet book still has a spread
  k       order-arrival decay: fill intensity ~ A * exp(-k * distance from mid). Estimated per
          leg as 1 / mean(|trade price - mid at trade time|), clamped to [k_min, k_max]
  tau     a ROLLING horizon (as_horizon_s). Settlement is a month away; using it would make the
          inventory term enormous. A rolling horizon is the usual choice for long-dated books.
  ticks   bid rounded down and ask rounded up to the tick, at least min_width_ticks apart
  cross   the side that REDUCES inventory may cross the book by up to as_max_cross_ticks
          (sell into the bid when long), which is how A-S closes positions. The side that
          ADDS inventory never touches the opposite best price.
  exit    with >= as_exit_at_touch_lots of inventory, the reducing side is never quoted behind
          the market's own best price on that side (thin books give a low k and a wide A-S
          spread, which would otherwise park the exit quote where it never fills)
  bounds  the reservation price is kept inside the tradable range [0.005, 0.995]
"""
from __future__ import annotations

import math

from .quoting import QuotePlan, microprice
from .stats import LegStats


def estimate_sigma2(stats: LegStats | None, now: float, window_s: float, step_s: float,
                    floor: float) -> float:
    """Per-second variance of the mid, from a step-sampled mid series."""
    if stats is None or not stats.tob:
        return floor
    samples = []
    t = now - window_s
    while t <= now:
        mid = stats.mid_at(t)
        if mid is not None:
            samples.append(mid)
        t += step_s
    if len(samples) < 3:
        return floor
    diffs = [b - a for a, b in zip(samples, samples[1:])]
    mean = sum(diffs) / len(diffs)
    var_step = sum((d - mean) ** 2 for d in diffs) / max(1, len(diffs) - 1)
    return max(floor, var_step / step_s)


def estimate_k(stats: LegStats | None, now: float, window_s: float, tick: float,
               default: float, k_min: float, k_max: float, min_trades: int = 10) -> float:
    """Arrival decay k = 1 / mean distance of trades from the mid at trade time."""
    if stats is None:
        return default
    dists = []
    for ts, price, _qty in stats.trades:
        if ts < now - window_s:
            continue
        mid = stats.mid_at(ts)
        if mid is not None:
            dists.append(abs(price - mid))
    if len(dists) < min_trades:
        return default
    mean = sum(dists) / len(dists)
    mean = max(mean, tick / 2)          # trades at mid would imply k -> infinity
    return max(k_min, min(k_max, 1.0 / mean))


def as_prices(fair: float, inventory_shares: float, sigma2: float, k: float, cfg,
              extra_half_ticks: int = 0) -> tuple[float, float, float]:
    """Continuous A-S quotes. Returns (reservation, bid, ask)."""
    q = inventory_shares / cfg.as_lot_shares
    risk = cfg.as_gamma * sigma2 * cfg.as_horizon_s
    reservation = min(1.0 - cfg.tick, max(cfg.tick, fair - q * risk))
    delta = risk + (2.0 / cfg.as_gamma) * math.log(1.0 + cfg.as_gamma / k)
    half = delta / 2 + extra_half_ticks * cfg.tick
    return reservation, reservation - half, reservation + half


def plan_quote_as(
    bids: list[tuple[float, float]],
    asks: list[tuple[float, float]],
    inventory: int,
    base_size: int,
    sigma2: float,
    k: float,
    cfg,
    extra_half_ticks: int = 0,
    reduce_only: bool = False,
) -> QuotePlan:
    plan = QuotePlan(floor_ticks=cfg.min_width_ticks)
    fair = microprice(bids, asks)
    if fair is None:
        plan.reason = "one side of the book is empty"
        return plan
    tick = cfg.tick
    bb, ba = cfg.ticks(bids[0][0]), cfg.ticks(asks[0][0])
    plan.fair, plan.best_bid, plan.best_ask = round(fair, 4), cfg.price(bb), cfg.price(ba)

    reservation, bid_raw, ask_raw = as_prices(fair, inventory, sigma2, k, cfg, extra_half_ticks)
    bid = math.floor(bid_raw / tick + 1e-9)
    ask = math.ceil(ask_raw / tick - 1e-9)
    if ask - bid < cfg.min_width_ticks:                     # keep the width floor, around r
        mid_t = (bid + ask) / 2
        bid = math.floor(mid_t - cfg.min_width_ticks / 2 + 1e-9)
        ask = bid + cfg.min_width_ticks

    # Crossing rules: only the inventory-reducing side may cross, and by at most N ticks.
    cross = cfg.as_max_cross_ticks
    bid_cap = ba - 1 + (cross if inventory < 0 else 0)     # buying reduces a short
    ask_floor = bb + 1 - (cross if inventory > 0 else 0)   # selling reduces a long
    # With real inventory, the reducing side sits at least at the market's best price on its side.
    if abs(inventory) >= cfg.as_exit_at_touch_lots * cfg.as_lot_shares:
        if inventory > 0:
            ask = min(ask, ba)          # sell no higher than the best ask
        else:
            bid = max(bid, bb)          # buy no lower than the best bid
    bid, ask = min(bid, bid_cap), max(ask, ask_floor)
    if ask <= bid:
        ask = bid + 1
    bid, ask = max(1, min(199, bid)), max(1, min(199, ask))

    # Sizes: liquidity-based base, shrunk on the side that adds inventory (as in the linear model).
    base = max(cfg.min_quote_size, min(cfg.max_quote_size, int(base_size)))
    bid_size = int(base * max(0.0, 1.0 - max(inventory, 0) / cfg.max_inventory))
    ask_size = int(base * max(0.0, 1.0 - max(-inventory, 0) / cfg.max_inventory))
    if reduce_only:
        if inventory > 0:
            bid_size = 0
        elif inventory < 0:
            ask_size = 0
        else:
            bid_size = ask_size = 0

    if bid_size > 0:
        plan.bid, plan.bid_size = cfg.price(bid), bid_size
    if ask_size > 0:
        plan.ask, plan.ask_size = cfg.price(ask), ask_size
    if plan.bid is not None and plan.ask is not None:
        plan.width_ticks = ask - bid
    plan.skew_ticks = int(round((reservation - fair) / tick))
    plan.reservation = round(reservation, 4)
    plan.as_half_spread_ticks = round((ask_raw - bid_raw) / 2 / tick, 2)
    plan.sigma2 = sigma2
    plan.k = round(k, 1)
    plan.reason = "ok" if plan.active else "no side to quote"
    return plan
