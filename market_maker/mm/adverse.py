"""Adverse-selection risk, per side of a leg.

Market makers lose when they trade with someone who knows where the price is going next. For each
side (bid / ask) we look for warning signs and, for each one, step that quote back from the touch
by one tick (capped). A quote further back fills less often, but mostly against less informed flow.

Signals (each adds one tick of "back-off" to the side at risk):
  markouts   our own recent fills on this side lost money 60 s later (average < 0, >= N fills)
             -> step back by ceil(average loss / tick)
  imbalance  top-of-book size is heavily one-sided: lots of bids vs few offers means buyers are
             pushing, so our ASK is likely to be run over (and vice versa)
  flow       recent trades were mostly buys (price above mid) -> step the ask back; mostly sells
             -> step the bid back
  cooldown   we were just filled on this side: don't immediately offer the same price again
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

from .inventory import Markouts
from .stats import LegStats


@dataclass
class SideRisk:
    bid_back: int = 0
    ask_back: int = 0
    reasons: list[str] = field(default_factory=list)


def _add(risk: SideRisk, side: str, ticks: int, reason: str) -> None:
    if ticks <= 0:
        return
    if side == "bid":
        risk.bid_back += ticks
    else:
        risk.ask_back += ticks
    risk.reasons.append(f"{side} -{ticks}t: {reason}")


def assess(
    exchange_id: str,
    stats: LegStats | None,
    markouts: Markouts,
    bids: list[tuple[float, float]],
    asks: list[tuple[float, float]],
    now: float,
    cfg,
) -> SideRisk:
    risk = SideRisk()
    tick = cfg.tick

    # 1. Our own markouts, per side.
    horizon = f"m{int(markouts.horizons[-1])}"
    for side in ("bid", "ask"):
        recent = [f for f in markouts.done
                  if f["exchange_id"] == exchange_id and f["kind"] == side
                  and f["ts"] >= now - cfg.adverse_window_s and f.get(horizon) is not None]
        if len(recent) >= cfg.adverse_min_fills:
            avg = sum(f[horizon] for f in recent) / len(recent)
            if avg < 0:
                _add(risk, side, min(cfg.adverse_max_back_ticks, math.ceil(-avg / tick - 1e-9)),
                     f"our {len(recent)} recent {side} fills lost {avg:+.4f} on average 60 s later")

    # 2. Top-of-book imbalance.
    if bids and asks:
        bq, aq = bids[0][1], asks[0][1]
        if bq + aq > 0:
            imbalance = (bq - aq) / (bq + aq)
            if imbalance >= cfg.imbalance_threshold:
                _add(risk, "ask", 1, f"book bid-heavy ({imbalance:+.2f}): buyers pushing")
            elif imbalance <= -cfg.imbalance_threshold:
                _add(risk, "bid", 1, f"book offer-heavy ({imbalance:+.2f}): sellers pushing")

    # 3. Recent trade flow (aggressor inferred from trade price vs the mid at the time).
    if stats is not None:
        buy = sell = 0.0
        for ts, price, qty in stats.trades:
            if ts < now - cfg.flow_window_s:
                continue
            mid = stats.mid_at(ts)
            if mid is None:
                continue
            if price > mid + 1e-9:
                buy += qty
            elif price < mid - 1e-9:
                sell += qty
        total = buy + sell
        if total >= cfg.flow_min_shares:
            net = (buy - sell) / total
            if net >= cfg.flow_threshold:
                _add(risk, "ask", 1, f"recent flow {buy:.0f} bought vs {sell:.0f} sold")
            elif net <= -cfg.flow_threshold:
                _add(risk, "bid", 1, f"recent flow {sell:.0f} sold vs {buy:.0f} bought")

    # 4. Cooldown after being filled on a side.
    for side in ("bid", "ask"):
        just = [f for f in markouts.done + markouts.pending
                if f["exchange_id"] == exchange_id and f["kind"] == side and now - f["ts"] < cfg.fill_cooldown_s]
        if just:
            _add(risk, side, 1, f"just filled on the {side}")

    risk.bid_back = min(risk.bid_back, cfg.adverse_max_back_ticks)
    risk.ask_back = min(risk.ask_back, cfg.adverse_max_back_ticks)
    return risk
