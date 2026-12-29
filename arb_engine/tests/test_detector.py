import pytest

from arb.detector import best, buy_ladder, detect, sell_ladder, top_of_book_edges, walk_single
from arb.models import ALL_NO, ALL_YES, Quote, to_tick
from tests.helpers import make_book, make_group

TWO = ["r", "d"]
THREE = ["e1", "e2", "e3"]


def test_two_party_all_no():
    # Kansas-style: R bid 0.71, D bid 0.30 -> sum 1.01 -> NO costs 0.29 + 0.70 = 0.99, pays >= 1.
    book = make_book("g", {"r": ([(0.71, 100)], [(0.72, 100)]), "d": ([(0.30, 100)], [(0.31, 100)])})
    [opp] = detect(book, make_group("g", TWO), min_edge=0.01)
    assert opp.kind == ALL_NO
    assert opp.qty == 100
    assert opp.total_cost == pytest.approx(99.0)
    assert opp.payout == pytest.approx(100.0)
    assert opp.profit == pytest.approx(1.0)
    assert [(l.exchange_id, l.side, l.action, l.price) for l in opp.legs] == [
        ("r", "no", "buy", 0.29), ("d", "no", "buy", 0.70)]


def test_two_party_below_min_edge():
    # Current live state: sum of bids 1.005 -> edge 0.005 < 0.01.
    book = make_book("g", {"r": ([(0.705, 100)], []), "d": ([(0.30, 100)], [])})
    assert detect(book, make_group("g", TWO), min_edge=0.01) == []
    assert detect(book, make_group("g", TWO), min_edge=0.005)[0].qty == 100


def test_three_party_all_no_pays_n_minus_one():
    book = make_book("g", {
        "e1": ([(0.40, 100)], []),
        "e2": ([(0.35, 100)], []),
        "e3": ([(0.30, 100)], []),
    })
    [opp] = detect(book, make_group("g", THREE), min_edge=0.01)
    assert opp.total_cost == pytest.approx(100 * 1.95)
    assert opp.payout == pytest.approx(200.0)
    assert opp.profit == pytest.approx(5.0)
    assert [leg.price for leg in opp.legs] == [0.60, 0.65, 0.70]


def test_all_yes_only_when_group_is_exhaustive():
    book = make_book("g", {"r": ([], [(0.60, 100)]), "d": ([], [(0.38, 100)])})
    assert detect(book, make_group("g", TWO), min_edge=0.01) == []
    [opp] = detect(book, make_group("g", TWO, allow_yes=True), min_edge=0.01)
    assert opp.kind == ALL_YES and opp.profit == pytest.approx(2.0)
    assert all(leg.side == "yes" for leg in opp.legs)


def test_depth_fraction_limits_size():
    book = make_book("g", {"r": ([(0.71, 100)], []), "d": ([(0.30, 100)], [])})
    [opp] = detect(book, make_group("g", TWO), 0.01, depth_fraction=0.7)
    assert opp.qty == 70


def test_walks_levels_until_edge_too_small():
    book = make_book("g", {
        "r": ([(0.72, 50), (0.71, 100), (0.70, 100)], []),
        "d": ([(0.30, 200)], []),
    })
    [opp] = detect(book, make_group("g", TWO), min_edge=0.01)
    # 50 sets at edge 0.02, 100 sets at edge 0.01, stop at 0.70 (edge 0.00).
    assert opp.qty == 150
    assert opp.marginal_edge == pytest.approx(0.01)
    assert opp.legs[0].price == 0.29          # NO limit = 1 - deepest bid used (0.71)


def test_missing_bid_on_a_leg_means_no_arb():
    book = make_book("g", {"r": ([(0.71, 100)], []), "d": ([], [(0.31, 100)])})
    assert detect(book, make_group("g", TWO), min_edge=0.01) == []


def test_missing_leg_book_means_no_arb():
    book = make_book("g", {"r": ([(0.71, 100)], [])})
    assert detect(book, make_group("g", TWO), min_edge=0.01) == []


def test_cash_and_quantity_caps():
    book = make_book("g", {"r": ([(0.71, 100)], []), "d": ([(0.30, 100)], [])})
    [opp] = detect(book, make_group("g", TWO), 0.01, max_cost=10.0)
    assert opp.qty == 10 and opp.total_cost <= 10.0       # floor(10 / 0.99)
    [opp] = detect(book, make_group("g", TWO), 0.01, max_qty=7)
    assert opp.qty == 7


def test_top_of_book_edges():
    group = make_group("g", TWO, allow_yes=True)
    quotes = {"r": Quote("r", 0.705, 0.715), "d": Quote("d", 0.30, 0.31)}
    edges = top_of_book_edges(group, quotes)
    assert edges[ALL_NO] == pytest.approx(0.005)
    assert edges[ALL_YES] == pytest.approx(1 - 1.025)
    assert top_of_book_edges(group, {"r": Quote("r", None, 0.7)})[ALL_NO] is None


def test_best_picks_highest_profit():
    book = make_book("g", {"r": ([(0.71, 100)], [(0.60, 100)]), "d": ([(0.30, 100)], [(0.38, 100)])})
    opps = detect(book, make_group("g", TWO, allow_yes=True), min_edge=0.01)
    assert {o.kind for o in opps} == {ALL_YES, ALL_NO}
    assert best(opps).kind == ALL_YES


def test_ladders_convert_to_no_terms():
    book = make_book("g", {"e1": ([(0.40, 5), (0.38, 7)], [(0.45, 3), (0.50, 4)])})
    eb = book.exchanges["e1"]
    assert [(l.price, l.qty) for l in buy_ladder(eb, "no")] == [(0.60, 5), (0.62, 7)]
    assert [(l.price, l.qty) for l in sell_ladder(eb, "no")] == [(0.55, 3), (0.50, 4)]
    assert buy_ladder(eb, "yes")[0].price == 0.45
    assert sell_ladder(eb, "yes")[0].price == 0.40


def test_walk_single():
    book = make_book("g", {"e1": ([], [(0.30, 4), (0.32, 10)])})
    filled, value, worst = walk_single(buy_ladder(book.exchanges["e1"], "yes"), 6)
    assert (filled, worst) == (6, 0.32)
    assert value == pytest.approx(4 * 0.30 + 2 * 0.32)


def test_to_tick():
    assert to_tick(0.3049999) == 0.305
    assert to_tick(0.0) == 0.005
    assert to_tick(1.0) == 0.995
