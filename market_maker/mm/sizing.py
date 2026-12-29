"""Order-size management: quote bigger where a market can pay for it and absorb it.

  base   = liquidity_fraction x typical best-level size, clamped to [min_quote_size, max_quote_size]
  score  = depth_score x flow_score x width_score                         (each 0..1)
           depth: typical best-level size / size_depth_ref
           flow:  shares traded per hour   / size_flow_ref
           width: (market spread - 2 ticks) / (size_width_ref_ticks - 2)
  size   = min(base x (1 + (size_max_mult - 1) x score),
               liquidity_fraction x typical best-level size,               (never a big slice of the book)
               max_quote_size_liquid)

No scale-up while the leg shows adverse-selection risk, or its spread is too narrow to earn on.

Risk limits scale with the size multiplier (capped at size_risk_mult_cap), so a bigger market
keeps the same behaviour in proportion: inventory limit, skew unit, exit threshold, race-loss cap.
"""
from __future__ import annotations

from dataclasses import dataclass, replace


@dataclass
class Sizing:
    size: int
    mult: float          # size multiplier applied to the base size
    risk_mult: float     # multiplier applied to inventory / race-loss limits
    score: float
    reason: str


def _clip(x: float) -> float:
    return max(0.0, min(1.0, x))


def size_for(summary: dict, best_bid_qty: float, best_ask_qty: float, market_w_ticks: int,
             adverse: bool, cfg, track: dict | None = None) -> Sizing:
    """track: our markout record on this leg, {"count": n, "avg_m60": x}. No scale-up until
    we have >= size_min_fills fills there with a non-negative average 60 s markout."""
    typical = ((summary.get("tw_bid_qty", 0) + summary.get("tw_ask_qty", 0)) / 2) if summary else 0.0
    if not typical:
        typical = (best_bid_qty + best_ask_qty) / 2
    base = max(cfg.min_quote_size, min(cfg.max_quote_size, int(cfg.liquidity_fraction * typical)))
    if adverse:
        return Sizing(base, 1.0, 1.0, 0.0, "base size: adverse-selection risk on this leg")
    if market_w_ticks < cfg.min_market_spread_ticks:
        return Sizing(base, 1.0, 1.0, 0.0, "base size: spread too narrow to earn on")
    if track is not None:
        n, avg = track.get("count", 0), track.get("avg_m60")
        if n < cfg.size_min_fills:
            return Sizing(base, 1.0, 1.0, 0.0, f"base size: only {n} of our fills here (need {cfg.size_min_fills})")
        if avg is None or avg < 0:
            return Sizing(base, 1.0, 1.0, 0.0, f"base size: our fills here lose {avg:+.4f} after 60 s"
                          if avg is not None else "base size: no markout record yet")
    depth = _clip(typical / cfg.size_depth_ref)
    flow = _clip((summary.get("volume_per_h", 0.0) if summary else 0.0) / cfg.size_flow_ref)
    width = _clip((market_w_ticks - 2) / max(1, cfg.size_width_ref_ticks - 2))
    score = depth * flow * width
    mult = 1.0 + (cfg.size_max_mult - 1.0) * score
    size = int(min(base * mult, cfg.liquidity_fraction * typical, cfg.max_quote_size_liquid))
    size = max(base, size)
    mult = size / base if base else 1.0
    risk_mult = min(mult, cfg.size_risk_mult_cap)
    reason = (f"x{mult:.1f}: depth {depth:.2f} (best ~{typical:.0f}), flow {flow:.2f}, width {width:.2f}"
              if mult > 1.01 else f"base size (score {score:.2f})")
    return Sizing(size, round(mult, 2), round(risk_mult, 2), round(score, 3), reason)


def leg_config(cfg, sizing: Sizing):
    """Per-leg copy of the config with risk limits scaled to the leg's size."""
    m = sizing.risk_mult
    if m <= 1.0:
        return cfg
    return replace(
        cfg,
        max_quote_size=max(cfg.max_quote_size, sizing.size),
        max_inventory=int(cfg.max_inventory * m),
        skew_unit_shares=max(1, int(round(cfg.skew_unit_shares * m))),
        exit_priority_shares=max(1, int(round(cfg.exit_priority_shares * m))),
        max_race_loss=cfg.max_race_loss * m,
    )
