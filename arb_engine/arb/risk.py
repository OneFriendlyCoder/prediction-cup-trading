"""Pre-trade checks. Every opportunity must pass all of them before an order is sent."""
from __future__ import annotations

from dataclasses import dataclass, field

from .config import Config
from .models import EPS, Opportunity


@dataclass
class RiskState:
    cash: float = 0.0
    last_trade_at: dict[str, float] = field(default_factory=dict)
    blocked: dict[str, str] = field(default_factory=dict)   # group_id -> reason


def max_spend(cfg: Config, cash: float) -> float:
    """Cash one arb may use: a share of cash, never touching the buffer."""
    if cash <= 0:
        return 0.0
    return max(0.0, min(cash * cfg.max_fraction, cash * (1.0 - cfg.cash_buffer)))


def pre_trade_check(
    opp: Opportunity, cfg: Config, state: RiskState, now: float, kill_active: bool
) -> str | None:
    """None when the trade may proceed, otherwise the reason it may not."""
    if kill_active:
        return "kill switch active"
    if opp.group_id in state.blocked:
        return f"group blocked: {state.blocked[opp.group_id]}"
    last = state.last_trade_at.get(opp.group_id)
    if last is not None and now - last < cfg.cooldown_seconds:
        return "cooldown after previous trade"
    if opp.qty <= 0:
        return "zero size"
    if opp.marginal_edge < cfg.min_edge - EPS:
        return f"edge {opp.marginal_edge:.4f} below minimum {cfg.min_edge}"
    if opp.profit < cfg.min_profit - EPS:
        return f"profit {opp.profit:.2f} below minimum {cfg.min_profit}"
    if opp.total_cost > max_spend(cfg, state.cash) + EPS:
        return f"cost {opp.total_cost:.2f} exceeds spend limit {max_spend(cfg, state.cash):.2f}"
    if cfg.max_sets_or_none is not None and opp.qty > cfg.max_sets:
        return f"size {opp.qty} exceeds max_sets {cfg.max_sets}"
    return None
