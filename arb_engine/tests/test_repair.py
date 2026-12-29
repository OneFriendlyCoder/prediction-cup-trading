import pytest

from arb.models import ALL_NO
from arb.repair import LegFill, apply_repair_fills, plan_repair
from tests.helpers import make_book

# Two-party race, all_no entry at NO 0.29 (R) and NO 0.70 (D): one set costs 0.99, pays >= 1.


def fills(q_r, q_d):
    return [LegFill("r", "no", "1", q_r, 0.29), LegFill("d", "no", "2", q_d, 0.70)]


def book(d_yes_bid):
    # Buying more NO on d hits YES bids on d (NO price = 1 - bid).
    # Selling NO on r hits YES asks on r (NO bid = 1 - ask).
    return make_book("g", {
        "r": ([(0.70, 100)], [(0.73, 100)]),
        "d": ([(d_yes_bid, 100)], [(0.32, 100)]),
    })


def test_balanced_needs_nothing():
    plan = plan_repair(fills(10, 10), ALL_NO, book(0.30), loss_cap=1.0)
    assert plan.action == "none"
    assert plan.expected_pnl == pytest.approx(10 - 9.9)


def test_complete_when_cheaper():
    plan = plan_repair(fills(10, 4), ALL_NO, book(0.29), loss_cap=1.0)
    # spent = 2.9 + 2.8 = 5.7
    # complete: buy 6 NO on d at 0.71 -> 10 - 5.7 - 4.26 = 0.04
    # unwind:   sell 6 NO on r at 0.27 -> 4 - 5.7 + 1.62 = -0.08
    assert plan.action == "complete"
    assert plan.expected_pnl == pytest.approx(0.04)
    [order] = plan.orders
    assert (order.exchange_id, order.side, order.action, order.qty, order.price) == (
        "d", "no", "buy", 6, 0.71)


def test_unwind_when_completion_is_expensive():
    plan = plan_repair(fills(10, 4), ALL_NO, book(0.10), loss_cap=1.0)
    # complete: 6 NO at 0.90 -> 10 - 5.7 - 5.4 = -1.1 ; unwind -0.08
    assert plan.action == "unwind"
    assert plan.expected_pnl == pytest.approx(-0.08)
    [order] = plan.orders
    assert (order.exchange_id, order.side, order.action, order.qty, order.price) == (
        "r", "no", "sell", 6, 0.27)


def test_hold_when_every_fix_exceeds_loss_cap():
    plan = plan_repair(fills(10, 4), ALL_NO, book(0.10), loss_cap=0.01)
    assert plan.action == "hold" and "cap" in plan.reason


def test_hold_when_no_liquidity():
    empty = make_book("g", {"r": ([], []), "d": ([], [])})
    plan = plan_repair(fills(10, 4), ALL_NO, empty, loss_cap=1.0)
    assert plan.action == "hold" and plan.expected_pnl is None


def test_apply_repair_fills_nets_buys_and_sells():
    original = fills(10, 4)
    bought = apply_repair_fills(original, [LegFill("d", "no", "9", 6, 0.71)], {"d": "buy"})
    assert [f.filled for f in bought] == [10, 10]
    assert bought[1].avg_price == pytest.approx((4 * 0.70 + 6 * 0.71) / 10)
    sold = apply_repair_fills(original, [LegFill("r", "no", "9", 6, 0.27)], {"r": "sell"})
    assert [f.filled for f in sold] == [4, 4]
