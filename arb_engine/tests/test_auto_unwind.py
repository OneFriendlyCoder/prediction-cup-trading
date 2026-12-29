"""Auto-unwind: sell arbitrage sets only when the bids clearly beat holding them to settlement."""
import sqlite3

from arb.engine import Engine
from arb.ledger import Ledger
from arb.models import ArbGroup, ExchangeBook, Leg, Level, Quote
from arb.unwind import arb_set_legs, auto_plan, record_unwind, top_set_bid

from .helpers import make_config


def book(ex, yes_asks):            # NO bids = 1 - YES asks
    return ExchangeBook(ex, None, bids=[], asks=[Level(p, q) for p, q in yes_asks])


LEGS = [{"exchange_id": "d", "party": "D", "qty": 100, "avg_cost": 0.60},
        {"exchange_id": "r", "party": "R", "qty": 100, "avg_cost": 0.39}]     # cost 0.99, pays 1


def test_sells_only_sets_clearly_above_payout_and_keeps_a_depth_cushion():
    books = {"d": book("d", [(0.38, 40), (0.39, 100)]),      # NO bids 0.62 x40, 0.61 x100
             "r": book("r", [(0.60, 100)])}                  # NO bid 0.40 x100
    # set prices: 40 @ 1.02, then 60 @ 1.01; premium 0.015 -> only the 1.02 sets qualify
    p, why = auto_plan(LEGS, books, 100, premium=0.015, depth_fraction=0.7, min_gain=0.5)
    assert p["fill_sets"] == 28 and p["worst_set_price"] == 1.02          # floor(40 x 0.7)
    assert abs(p["proceeds"] - 28 * 1.02) < 1e-9 and "over holding" in why


def test_no_unwind_when_bids_do_not_beat_payout_by_the_premium():
    books = {"d": book("d", [(0.395, 500)]), "r": book("r", [(0.60, 500)])}   # set price 1.005
    p, why = auto_plan(LEGS, books, 100, premium=0.01, depth_fraction=0.7, min_gain=0.5)
    assert p is None and "<" in why


def test_min_gain_blocks_tiny_unwinds():
    books = {"d": book("d", [(0.38, 2)]), "r": book("r", [(0.60, 2)])}       # 1 set (after 0.7) at 1.02
    p, why = auto_plan(LEGS, books, 100, premium=0.01, depth_fraction=0.7, min_gain=0.5)
    assert p is None and "gain over holding" in why


def test_set_legs_exclude_value_bets_and_market_maker_races():
    rows = [{"exchangeId": "d", "quantity": -150, "costBasis": 90.0},
            {"exchangeId": "r", "quantity": -100, "costBasis": 39.0},
            {"exchangeId": "x", "quantity": -50, "costBasis": 20.0},
            {"exchangeId": "y", "quantity": -50, "costBasis": 25.0}]
    markets = {"d": {"group_id": "g1", "party": "D", "race": "R1"}, "r": {"group_id": "g1", "party": "R", "race": "R1"},
               "x": {"group_id": "g2", "party": "D", "race": "R2"}, "y": {"group_id": "g2", "party": "R", "race": "R2"}}
    vb = {"d": {"side": "no", "held": 50, "cost": 30.0}}               # 50 of d's NO shares are a value bet
    out = arb_set_legs(rows, markets, vb, mm={"x"})                    # g2 is a market-maker race
    assert set(out) == {"g1"} and out["g1"]["sets"] == 100
    assert {l["exchange_id"]: l["avg_cost"] for l in out["g1"]["legs"]} == {"d": 0.6, "r": 0.39}


def test_top_set_bid_uses_yes_asks():
    g = {"legs": [{"exchange_id": "d"}, {"exchange_id": "r"}]}
    assert abs(top_set_bid(g, {"d": Quote("d", 0.37, 0.38), "r": Quote("r", 0.59, 0.60)}) - 1.02) < 1e-9
    assert top_set_bid(g, {"d": Quote("d", 0.37, None), "r": Quote("r", 0.59, 0.60)}) is None


def test_record_unwind_logs_gain_over_holding(tmp_path):
    db = tmp_path / "arb.sqlite"
    Ledger(db).conn.close()
    plan_ = {"fill_sets": 10, "proceeds": 10.2, "pnl_vs_holding": 0.2, "worst_set_price": 1.02,
             "payout_per_set": 1, "legs": [{"exchange_id": "d", "limit": 0.62}, {"exchange_id": "r", "limit": 0.40}]}
    result = {"ok": True, "sold_sets": 10, "proceeds": 10.2, "message": "Sold 10 sets",
              "orders": [{"exchange_id": "d", "filled": 10, "qty": 10, "proceeds": 6.2, "avg_cost": 0.6, "order_id": "1"},
                         {"exchange_id": "r", "filled": 10, "qty": 10, "proceeds": 4.0, "avg_cost": 0.39, "order_id": "2"}]}
    assert record_unwind(db, "g1", "Race", plan_, result, "auto-unwind") == 0.2
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT status, sets, expected_pnl FROM outcomes").fetchone() == ("unwound", 10, 0.2)
    assert conn.execute("SELECT count(*) FROM fills").fetchone()[0] == 2


class Exchange:
    """Just enough of the API for one auto-unwind."""

    def __init__(self):
        self.posts = []

    def get(self, path, params=None):
        if path.endswith("/portfolio/positions"):
            return {"positions": [{"exchangeId": "d", "quantity": -100, "costBasis": 60.0},
                                  {"exchangeId": "r", "quantity": -100, "costBasis": 39.0}]}
        if path == "/orders":
            return {"data": []}
        if path.endswith("/orderbook"):
            asks = {"d": [{"price": 0.38, "quantity": 100}], "r": [{"price": 0.60, "quantity": 100}]}[path.split("/")[2]]
            return {"exchangeId": path.split("/")[2], "bids": [], "asks": asks}
        if path.startswith("/tournaments/"):
            return {"myBalance": 1000}
        raise AssertionError(f"unexpected GET {path}")

    def post(self, path, body):
        self.posts.append(body)
        return {"orderId": str(len(self.posts)), "quantityTraded": body["quantity"],
                "totalCost": body["quantity"] * body["price"], "open": False}


def test_engine_auto_unwind_end_to_end(tmp_path):
    cfg = make_config(unwind_enabled=True, depth_fraction=0.7, db_path=tmp_path / "arb.sqlite",
                      vb_db=tmp_path / "none.sqlite", mm_state=tmp_path / "none.json", kill_file=tmp_path / "KILL")
    client = Exchange()
    eng = Engine(cfg, client, Ledger(cfg.db_path), clock=lambda: 1000.0, sleep=lambda s: None)
    eng.tournament = {"id": "t", "slug": "cup"}
    eng.groups = [ArbGroup("g1", "Race", (Leg("m1", "d", "D", ""), Leg("m2", "r", "R", "")), False, True, None)]
    eng.last_quotes = {"d": Quote("d", 0.37, 0.38), "r": Quote("r", 0.59, 0.60)}     # set bid 1.02
    done = eng.auto_unwind()
    assert done and done[0]["sold_sets"] == 70                                        # 0.7 of 100
    assert {(p["exchangeId"], p["action"], p["side"], p["quantity"]) for p in client.posts} == \
        {("d", "sell", "no", 70), ("r", "sell", "no", 70)}
    assert abs(done[0]["gain"] - 70 * 0.02) < 1e-6


def test_own_realized_sums_the_engines_own_sells(tmp_path):
    from arb.ledger import own_realized
    db = tmp_path / "arb.sqlite"
    led = Ledger(db)
    oid = led.conn.execute("INSERT INTO opportunities (signature, group_id) VALUES ('s', 'g')").lastrowid
    for status, pnl, detail in [("flattened_manual", -0.3, "manual sell"), ("repaired", -0.05, "unwind: 0 sets"),
                                ("repaired", 0.10, "complete: 10 sets"), ("filled", 0.25, "10 sets")]:
        led.record_outcome(oid, status, 10, pnl, detail)
    led.record_realized("g", "auto-unwind", 1.5, "sold 10 sets")
    assert own_realized(db) == {"square_offs": -0.3, "repair_unwinds": -0.05, "unwinds": 1.5, "total": 1.15}


def test_record_unwind_stores_realized_vs_cost(tmp_path):
    from arb.ledger import own_realized
    db = tmp_path / "arb.sqlite"
    Ledger(db).conn.close()
    plan_ = {"fill_sets": 10, "proceeds": 10.2, "pnl_vs_holding": 0.2, "worst_set_price": 1.02,
             "payout_per_set": 1, "legs": [{"exchange_id": "d", "limit": 0.62}, {"exchange_id": "r", "limit": 0.40}]}
    result = {"ok": True, "sold_sets": 10, "proceeds": 10.2, "message": "Sold 10 sets",
              "orders": [{"exchange_id": "d", "filled": 10, "qty": 10, "proceeds": 6.2, "avg_cost": 0.6, "order_id": "1"},
                         {"exchange_id": "r", "filled": 10, "qty": 10, "proceeds": 4.0, "avg_cost": 0.39, "order_id": "2"}]}
    record_unwind(db, "g1", "Race", plan_, result, "auto-unwind")
    assert own_realized(db)["unwinds"] == round(10.2 - 10 * 0.99, 4)       # vs cost, not vs holding
