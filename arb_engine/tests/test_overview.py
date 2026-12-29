from arb.models import ExchangeBook, Level
from arb.overview import directional_legs, exit_preview, valid_price

MARKETS = {
    "a": {"group_id": "g1", "party": "D", "race": "Race 1"},
    "b": {"group_id": "g1", "party": "R", "race": "Race 1"},
    "c": {"group_id": "g2", "party": "D", "race": "Race 2"},
    "d": {"group_id": "g2", "party": "R", "race": "Race 2"},
    "m": {"group_id": "g3", "party": "D", "race": "Race 3"},
    "n": {"group_id": "g3", "party": "R", "race": "Race 3"},
}


def pos(ex, qty, avg, mark):
    return {"exchangeId": ex, "quantity": qty, "avgCost": avg, "marketValue": abs(qty) * mark}


def test_balanced_sets_are_not_directional_but_extra_no_is():
    rows = [pos("a", -10, 0.40, 0.42), pos("b", -13, 0.55, 0.50)]
    legs = directional_legs(rows, MARKETS, set())
    assert len(legs) == 1
    leg = legs[0]
    assert (leg["exchange_id"], leg["side"], leg["qty"], leg["sets"], leg["held"]) == ("b", "no", 3, 10, 13)
    assert leg["unrealized"] == round(3 * (0.50 - 0.55), 4)


def test_missing_leg_means_no_sets_and_yes_is_always_directional():
    rows = [pos("c", -5, 0.30, 0.30), pos("a", 4, 0.20, 0.25), pos("b", -4, 0.6, 0.6)]
    legs = {l["exchange_id"]: l for l in directional_legs(rows, MARKETS, set())}
    assert legs["c"]["qty"] == 5 and legs["c"]["sets"] == 0          # race 2 lacks the R leg
    assert legs["a"]["side"] == "yes" and legs["a"]["qty"] == 4
    assert legs["b"]["qty"] == 4                                     # no complete set in race 1


def test_market_maker_inventory_is_fully_directional():
    rows = [pos("m", -6, 0.5, 0.5), pos("n", -6, 0.5, 0.5)]
    legs = directional_legs(rows, MARKETS, {"m"})
    assert [(l["exchange_id"], l["qty"], l["strategy"]) for l in legs] == [("m", 6, "market maker")]


BOOK = ExchangeBook("x", None, bids=[Level(0.40, 5), Level(0.38, 10)], asks=[Level(0.45, 4), Level(0.47, 20)])


def test_exit_preview_yes_walks_bids():
    p = exit_preview(BOOK, "yes", 8, avg_cost=0.30)
    assert p["fill_now"] == 8 and p["best_price"] == 0.40 and p["worst_price"] == 0.38
    assert p["proceeds_now"] == round(5 * 0.40 + 3 * 0.38, 4)
    assert p["pnl_now"] == round(5 * 0.40 + 3 * 0.38 - 8 * 0.30, 4)


def test_exit_preview_no_uses_one_minus_asks_and_limit():
    p = exit_preview(BOOK, "no", 10, avg_cost=0.50, limit=0.55)
    assert p["best_price"] == 0.55
    assert p["fill_now"] == 4 and p["resting_qty"] == 6               # 0.53 is below the limit
    assert p["pnl_now"] == round(4 * (0.55 - 0.50), 4)
    assert p["pnl_if_all_at_limit"] == round(10 * 0.05, 4)
    assert p["pnl_if_rest_fills"] == round(10 * 0.05, 4)


def test_exit_preview_empty_book():
    p = exit_preview(ExchangeBook("x", None, [], []), "yes", 3, 0.2)
    assert p["fill_now"] == 0 and p["best_price"] is None and p["pnl_now"] == 0.0


def test_valid_price():
    assert valid_price(0.005) and valid_price(0.42) and valid_price(0.995)
    assert not valid_price(0.0) and not valid_price(1.0) and not valid_price(0.4213)
