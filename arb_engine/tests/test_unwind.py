from arb.models import ExchangeBook, Level
from arb.unwind import execute, plan, set_segments


def book(ex, yes_asks):
    # NO bids come from YES asks: NO bid = 1 - YES ask
    return ExchangeBook(ex, None, bids=[], asks=[Level(p, q) for p, q in yes_asks])


BOOKS = {
    "d": book("d", [(0.40, 30), (0.41, 100)]),     # NO bids 0.60 x30, 0.59 x100
    "r": book("r", [(0.61, 50), (0.62, 100)]),     # NO bids 0.39 x50, 0.38 x100
}
LEGS = [{"exchange_id": "d", "party": "D", "qty": 100, "avg_cost": 0.595},
        {"exchange_id": "r", "party": "R", "qty": 100, "avg_cost": 0.39}]


def test_segments_walk_legs_together():
    segs = set_segments([BOOKS["d"], BOOKS["r"]], 100)
    assert [(c, p) for c, p, _ in segs] == [(30, 0.99), (20, 0.98), (50, 0.97)]


def test_plan_now_and_breakeven():
    p = plan(LEGS, BOOKS, 100)
    assert p["cost_per_set"] == 0.985 and p["payout_per_set"] == 1
    assert p["fill_sets"] == 100 and p["proceeds"] == round(30 * 0.99 + 20 * 0.98 + 50 * 0.97, 4)
    assert p["pnl"] == round(p["proceeds"] - 100 * 0.985, 4)
    assert p["breakeven_sets"] == 30 and p["set_bid"] == 0.99
    assert [l["limit"] for l in p["legs"]] == [0.59, 0.38]


def test_plan_with_minimum_set_price():
    p = plan(LEGS, BOOKS, 100, min_set_price=0.98)
    assert p["fill_sets"] == 50 and p["worst_set_price"] == 0.98 and p["pnl"] == round(30 * 0.005 - 20 * 0.005, 4)


class FakeClient:
    def __init__(self, fills):
        self.fills, self.posts = fills, []

    def post(self, path, body):
        self.posts.append(body)
        filled = self.fills[body["exchangeId"]]
        return {"orderId": str(len(self.posts)), "quantityTraded": min(filled, body["quantity"]),
                "totalCost": min(filled, body["quantity"]) * body["price"], "open": False}


def test_execute_sells_thinnest_leg_first_then_matches():
    p = plan(LEGS, BOOKS, 40)
    client = FakeClient({"d": 25, "r": 40})            # d is thinner at the top: sold first, fills 25
    out = execute(client, "t", p)
    assert client.posts[0]["exchangeId"] == "d" and client.posts[1]["quantity"] == 25
    assert out["sold_sets"] == 25 and out["ok"]
