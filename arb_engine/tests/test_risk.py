from arb.models import ALL_YES, Opportunity
from arb.risk import RiskState, max_spend, pre_trade_check
from tests.helpers import make_config


def opp(qty=10, cost=9.5, profit=0.5, edge=0.05, group="g1"):
    return Opportunity(group, ALL_YES, qty, (), cost, cost + profit, profit, edge, {})


def test_max_spend():
    cfg = make_config(max_fraction=0.02, cash_buffer=0.2)
    assert max_spend(cfg, 100_000) == 2_000
    assert max_spend(cfg, 0) == 0
    assert max_spend(make_config(max_fraction=0.9, cash_buffer=0.2), 100) == 80


def test_passes_when_everything_ok():
    state = RiskState(cash=100_000)
    assert pre_trade_check(opp(), make_config(), state, now=1000, kill_active=False) is None


def test_kill_switch():
    assert pre_trade_check(opp(), make_config(), RiskState(cash=1e5), 0, True) == "kill switch active"


def test_blocked_market():
    state = RiskState(cash=1e5, blocked={"g1": "unbalanced"})
    assert "blocked" in pre_trade_check(opp(), make_config(), state, 0, False)


def test_cooldown():
    state = RiskState(cash=1e5, last_trade_at={"g1": 990})
    assert "cooldown" in pre_trade_check(opp(), make_config(), state, 1000, False)
    assert pre_trade_check(opp(), make_config(), state, 1100, False) is None


def test_min_profit_and_edge():
    cfg = make_config(min_profit=1.0)
    assert "profit" in pre_trade_check(opp(profit=0.5), cfg, RiskState(cash=1e5), 0, False)
    assert "edge" in pre_trade_check(opp(edge=0.005), make_config(), RiskState(cash=1e5), 0, False)


def test_spend_limit_and_size_cap():
    cfg = make_config(max_fraction=0.02)
    assert "spend limit" in pre_trade_check(opp(cost=500), cfg, RiskState(cash=1_000), 0, False)
    assert "max_sets" in pre_trade_check(opp(qty=11), make_config(max_sets=10),
                                             RiskState(cash=1e5), 0, False)
