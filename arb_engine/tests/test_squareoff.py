import pytest

from arb.squareoff import execute_square_off, plan_square_off
from tests.helpers import FakeClient, make_book

MARKETS = {
    "994": {"group_id": "race:mi", "party": "Democratic Party", "race": "Governor of Michigan"},
    "995": {"group_id": "race:mi", "party": "Republican Party", "race": "Governor of Michigan"},
    "860": {"group_id": "race:id", "party": "Republican Party", "race": "Governor of Idaho"},
    "859": {"group_id": "race:id", "party": "Democratic Party", "race": "Governor of Idaho"},
}
# Michigan today: 20 NO on D (avg 0.0965), 10 NO on R -> 10 sets kept, 10 extra NO on D.
POSITIONS = [
    {"exchangeId": "994", "quantity": -20, "avgCost": 0.0965},
    {"exchangeId": "995", "quantity": -10, "avgCost": 0.905},
]
# Selling NO on 994 hits YES asks: best ask 0.91 -> NO bid 0.09.
BOOKS = make_book("race:mi", {
    "994": ([(0.905, 35)], [(0.91, 8014), (0.92, 430)]),
    "995": ([(0.08, 593)], [(0.085, 3689)]),
}).exchanges


def test_plan_sells_only_the_unhedged_shares():
    plan = plan_square_off("race:mi", POSITIONS, MARKETS, BOOKS)
    assert plan["sets_kept"] == 10 and plan["ok"]
    [order] = plan["orders"]
    assert (order["exchange_id"], order["side"], order["action"], order["qty"], order["limit"]) == (
        "994", "no", "sell", 10, 0.09)
    assert order["est_proceeds"] == pytest.approx(0.90)
    assert order["est_pnl"] == pytest.approx(0.90 - 10 * 0.0965)


def test_plan_with_only_one_leg_held_sells_everything():
    positions = [{"exchangeId": "860", "quantity": -10, "avgCost": 0.03}]
    books = make_book("race:id", {"860": ([], [(0.975, 249)]), "859": ([], [])}).exchanges
    plan = plan_square_off("race:id", positions, MARKETS, books)
    assert plan["sets_kept"] == 0
    assert [(o["exchange_id"], o["qty"], o["limit"]) for o in plan["orders"]] == [("860", 10, 0.025)]


def test_balanced_race_has_nothing_to_do():
    positions = [{"exchangeId": "994", "quantity": -10, "avgCost": 0.1},
                 {"exchangeId": "995", "quantity": -10, "avgCost": 0.9}]
    plan = plan_square_off("race:mi", positions, MARKETS, BOOKS)
    assert plan["orders"] == [] and not plan["ok"]


def test_thin_book_blocks_square_off():
    books = make_book("race:mi", {"994": ([], [(0.91, 3)]), "995": ([], [])}).exchanges
    plan = plan_square_off("race:mi", POSITIONS, MARKETS, books)
    assert not plan["ok"] and not plan["orders"][0]["liquidity_ok"]


def routes(extra=None):
    base = {
        ("GET", "/orders"): {"data": []},
        ("GET", "/tournaments/cup/portfolio/positions"): {"positions": POSITIONS},
        ("GET", "/exchanges/994/orderbook"): {"exchangeId": "994", "bids": [{"price": 0.905, "quantity": 35}],
                                              "asks": [{"price": 0.91, "quantity": 8014}]},
        ("GET", "/exchanges/995/orderbook"): {"exchangeId": "995", "bids": [{"price": 0.08, "quantity": 593}],
                                              "asks": [{"price": 0.085, "quantity": 3689}]},
    }
    base.update(extra or {})
    return base


TOURNAMENT = {"id": "t1", "slug": "cup"}


def test_execute_sends_one_sell_and_records(tmp_path):
    sent = []

    def order(body):
        sent.append(body)
        return {"orderId": 7, "open": False, "quantityTraded": 10, "totalCost": 0.9}

    client = FakeClient(routes({("POST", "/orders"): order}))
    out = execute_square_off(client, TOURNAMENT, "race:mi", MARKETS, tmp_path / "none.sqlite")
    assert out["ok"] and out["realized_pnl"] == pytest.approx(0.90 - 0.965)
    [body] = sent
    assert {k: body[k] for k in ("exchangeId", "side", "action", "quantity", "price", "tournamentId")} == {
        "exchangeId": "994", "side": "no", "action": "sell", "quantity": 10, "price": 0.09, "tournamentId": "t1"}
    assert body["idempotencyKey"].startswith("squareoff-")


def test_execute_refuses_while_orders_rest_on_the_race(tmp_path):
    client = FakeClient(routes({("GET", "/orders"): {"data": [{"exchangeId": "995"}]}}))
    out = execute_square_off(client, TOURNAMENT, "race:mi", MARKETS, tmp_path / "none.sqlite")
    assert not out["ok"] and "resting orders" in out["message"]
    assert not client.calls_to("POST", "/orders")


def test_execute_cancels_a_resting_remainder(tmp_path):
    client = FakeClient(routes({
        ("POST", "/orders"): {"orderId": 8, "open": True, "quantityTraded": 4, "totalCost": 0.36},
        ("POST", "/orders/cancel-all"): {"cancelled": 1},
        ("GET", "/orders/8/fills"): {"totalQuantityFilled": -4, "avgFillPrice": 0.91},
    }))
    out = execute_square_off(client, TOURNAMENT, "race:mi", MARKETS, tmp_path / "none.sqlite")
    assert client.calls_to("POST", "/orders/cancel-all") == [{"exchangeId": "994", "tournamentId": "t1"}]
    assert not out["ok"] and "Partly" in out["message"]
    assert out["results"][0]["filled"] == 4
    assert out["results"][0]["proceeds"] == pytest.approx(4 * 0.09)
