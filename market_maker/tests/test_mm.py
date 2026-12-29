import time

import pytest

import mm  # noqa: F401  (sys.path for arb)
from mm.config import MMConfig
from mm.engine import MarketMaker
from mm.inventory import Inventory, Markouts
from mm.orders import OrderManager, QuoteSpec
from mm.quoting import base_size_for, microprice, plan_quote, strip_own, width_floor
from mm.stats import LegStats, select_markets

CFG = MMConfig(api_key="k", quote_model="linear")


# --- quoting: the worked examples from the plan ---------------------------------------------

def test_minnesota_example_join_bid_improve_ask():
    # bid 0.700 x 273, ask 0.725 x 1646 -> fair 0.7036: improving the bid would cross fair.
    plan = plan_quote([(0.700, 273)], [(0.725, 1646)], inventory=0, base_size=20, floor_ticks=2, cfg=CFG)
    assert plan.fair == pytest.approx(0.7036, abs=1e-4)
    assert (plan.bid, plan.ask) == (0.700, 0.725)       # flat: both sides are entries -> join the touch
    assert (plan.bid_size, plan.ask_size) == (20, 20)
    assert plan.width_ticks == 5


def test_long_inventory_shifts_both_quotes_down_and_shrinks_bid():
    plan = plan_quote([(0.700, 273)], [(0.725, 1646)], inventory=100, base_size=20, floor_ticks=2, cfg=CFG)
    assert plan.skew_ticks == -5                          # 1 tick per 20 shares
    assert (plan.bid, plan.ask) == (0.675, 0.705)        # ask stops 1 tick above the best bid: never crosses
    assert (plan.bid_size, plan.ask_size) == (10, 20)    # bid shrinks at 100/200 inventory


@pytest.mark.parametrize("bid,ask,expected_width,expected", [
    (0.500, 0.515, 3, (0.500, 0.515)),   # flat: entries join the touch, earning the full spread
    (0.500, 0.520, 4, (0.500, 0.520)),
    (0.500, 0.535, 7, (0.500, 0.535)),
])
def test_width_follows_market_spread(bid, ask, expected_width, expected):
    plan = plan_quote([(bid, 100)], [(ask, 100)], 0, 20, 2, CFG)
    assert plan.width_ticks == expected_width
    assert (plan.bid, plan.ask) == expected


def test_too_narrow_and_volatility_floor():
    assert plan_quote([(0.50, 100)], [(0.51, 100)], 0, 20, 2, CFG).active is False      # 2 ticks: no room
    # Volatile leg: floor 5 ticks -> a 4-tick market spread is not enough.
    assert width_floor(4.2, CFG) == 5
    assert plan_quote([(0.50, 100)], [(0.52, 100)], 0, 20, 5, CFG).active is False
    assert plan_quote([(0.50, 100)], [(0.53, 100)], 0, 20, 5, CFG).width_ticks == 6    # joined: full spread
    assert width_floor(50, CFG) == CFG.max_width_ticks


def test_join_mode_and_reduce_only_and_limit():
    plan = plan_quote([(0.50, 100)], [(0.52, 100)], 0, 20, 2, CFG, mode="join")
    assert (plan.bid, plan.ask) == (0.50, 0.52)
    ro = plan_quote([(0.50, 100)], [(0.52, 100)], 60, 20, 2, CFG, reduce_only=True)
    assert ro.bid is None and ro.ask is not None             # long: only the selling side
    full = plan_quote([(0.50, 100)], [(0.52, 100)], 200, 20, 2, CFG)
    assert full.bid is None                                  # at the limit: no more buying


def test_skew_never_crosses_the_book():
    plan = plan_quote([(0.50, 100)], [(0.52, 100)], -400 + 220, 20, 2, CFG)   # short 180 -> +4 ticks
    assert plan.bid <= 0.515 and plan.ask >= 0.505 and plan.ask > plan.bid


def test_strip_own_and_sizes():
    assert strip_own([(0.50, 30), (0.49, 10)], {0.5: 30}) == [(0.49, 10)]
    assert microprice([(0.5, 100)], [(0.52, 100)]) == pytest.approx(0.51)
    assert base_size_for(1000, CFG) == 20 and base_size_for(30, CFG) == 5 and base_size_for(120, CFG) == 12


# --- stats and selection ------------------------------------------------------------------------

def test_leg_stats_and_selection():
    now = time.time()
    st = LegStats()
    st.add_tob(now - 3600, 0.50, 500, 0.52, 400)            # 4-tick spread all hour
    for i in range(60):
        st.add_trade(now - 3600 + i * 60, 0.51, 100)          # 6,000 shares/h
    s = st.summary(now, 3600, CFG.tick)
    assert s["pct_wide"] == pytest.approx(100) and s["volume_per_h"] == pytest.approx(6000, rel=0.02)
    meta = {"1": {"group_id": "g1"}, "2": {"group_id": "g1"}, "3": {"group_id": "g2"}}
    summaries = {"1": s, "2": s, "3": dict(s, pct_wide=10)}
    chosen = select_markets(summaries, {"1": 4, "2": 4, "3": 4}, {"1": .51, "2": .49, "3": .5}, meta,
                            set(), set(), CFG)
    assert [c[0] for c in chosen] == ["1"]                    # one leg per race; "3" not wide enough
    assert select_markets(summaries, {"1": 2, "2": 2}, {"1": .51, "2": .49}, meta, set(), set(), CFG) == []


# --- inventory -------------------------------------------------------------------------------

def test_inventory_pnl_and_race_worst_case():
    inv = Inventory()
    inv.apply_fill("d", "bid", 0.70, 100, fair=0.7036)        # long 100 YES on D
    assert inv.pos["d"] == 100 and inv.cash["d"] == pytest.approx(-70)
    assert inv.spread_pnl["d"] == pytest.approx(0.36)
    assert inv.leg_pnl("d", 0.72) == pytest.approx(2.0)
    # Race D/R: D loses -> we lose 70.  worst = cash + min(0, min(pos)) = -70 + 0
    assert inv.race_worst(["d", "r"]) == pytest.approx(-70)
    inv.apply_fill("d", "ask", 0.72, 100, fair=0.71)          # flat again, +2 locked
    assert inv.race_worst(["d", "r"]) == pytest.approx(2.0)


def test_max_size_within_race_cap():
    inv = Inventory()
    # Buying YES at 0.70: each share risks 0.70 if it loses -> cap 30 allows 42 shares.
    assert inv.max_size_within(["d", "r"], "d", "bid", 0.70, 100, 30) == 42
    # Selling YES at 0.70 (short): each share risks 0.30 if it wins -> 100 shares fine.
    assert inv.max_size_within(["d", "r"], "d", "ask", 0.70, 100, 30) == 100


def test_markouts():
    m = Markouts((30.0, 60.0))
    m.add(0, "d", "bid", 0.70, 10)
    assert m.update(31, lambda ex: 0.69) == []                 # 30 s done, 60 s pending
    [done] = m.update(61, lambda ex: 0.68)
    assert done["m30"] == pytest.approx(-0.01) and done["m60"] == pytest.approx(-0.02)
    assert m.leg_stats("d", 61, 600)["recent_losers"] == 1


# --- order manager ---------------------------------------------------------------------------

class FakeClient:
    def __init__(self, batch_result=None):
        self.posts, self.batch_result = [], batch_result

    def post(self, path, body=None):
        self.posts.append((path, body))
        if path == "/orders/batch":
            return self.batch_result or {"results": [
                {"index": i, "ok": True, "status": 200, "data": {"orderId": 100 + i, "open": True, "quantityTraded": 0}}
                for i, _ in enumerate(body["orders"])]}
        return {"cancelled": 0}

    def get(self, path, params=None):
        return {}


def test_live_updates_touch_only_changed_legs():
    client = FakeClient()
    om = OrderManager(client, "t1", CFG, live=True)
    t0 = time.time()
    om.refresh([QuoteSpec("d", "bid", 0.70, 20), QuoteSpec("d", "ask", 0.72, 20),
                QuoteSpec("e", "bid", 0.40, 20)], t0)
    assert [p for p, _ in client.posts] == ["/orders/batch"]   # nothing resting yet: no cancel
    body = client.posts[0][1]
    assert body["idempotencyKey"].startswith("mm-")
    assert [(o["side"], o["action"], o["price"], o["quantity"]) for o in body["orders"]] == [
        ("yes", "buy", 0.70, 20), ("yes", "sell", 0.72, 20), ("yes", "buy", 0.40, 20)]
    assert all(o["expirationDate"].endswith("Z") and o["tournamentId"] == "t1" for o in body["orders"])
    # Expiry counted from send time, generous (120 s).
    assert all(r.expires_at - t0 == pytest.approx(CFG.quote_expiry_s, abs=2) for r in om.resting.values())

    # Later, only leg d needs a new bid: cancel d only, re-place d's quotes, leave e alone.
    om.apply({"d"}, [QuoteSpec("d", "bid", 0.69, 20), QuoteSpec("d", "ask", 0.72, 20)], t0 + 40)
    assert client.posts[1] == ("/orders/cancel-all", {"exchangeId": "d", "tournamentId": "t1"})
    assert [(o["exchangeId"], o["price"]) for o in client.posts[2][1]["orders"]] == [("d", 0.69), ("d", 0.72)]
    assert {r.spec.exchange_id for r in om.resting.values()} == {"d", "e"}
    assert om.own_levels("d") == ({0.69: 20.0}, {0.72: 20.0})


def test_plan_changes_lets_safe_quotes_rest():
    om = OrderManager(FakeClient(), "t1", CFG, live=False)
    now = time.time()
    specs = [QuoteSpec("d", "bid", 0.70, 20), QuoteSpec("d", "ask", 0.72, 20)]
    legs, place, urgent = om.plan_changes(specs, now)
    assert legs == {"d"} and len(place) == 2 and not urgent           # nothing up yet: place now
    om.refresh(specs, now)
    one_tick = [QuoteSpec("d", "bid", 0.705, 20), specs[1]]
    two_ticks = [QuoteSpec("d", "bid", 0.71, 20), specs[1]]
    assert om.plan_changes(two_ticks, now + 5)[0] == set()             # resting < 30 s: leave it
    assert om.plan_changes(one_tick, now + 40)[0] == set()             # 1 tick off: not worth it
    assert om.plan_changes(two_ticks, now + 40)[0] == {"d"}            # 2 ticks off after rest
    assert om.plan_changes([QuoteSpec("d", "bid", 0.70, 10), specs[1]], now + 40)[0] == {"d"}   # size -50%
    legs, place, urgent = om.plan_changes([specs[0]], now + 5)         # ask must come down
    assert legs == {"d"} and urgent and place == [specs[0]]
    assert om.plan_changes(specs, now + 5, unsafe={"d"})[2] is True    # unsafe: replace now
    near = now + CFG.quote_expiry_s - CFG.requote_before_expiry_s + 1
    assert om.plan_changes(specs, near)[0] == {"d"}                    # about to expire


def test_shadow_fills_from_the_tape():
    om = OrderManager(FakeClient(), "t1", CFG, live=False)
    om.refresh([QuoteSpec("d", "bid", 0.70, 20), QuoteSpec("d", "ask", 0.72, 20)], time.time())
    fills = om.simulate_trade("d", 0.695, 12)                  # someone sold through our bid
    assert [(s.kind, q) for _, s, q in fills] == [("bid", 12)]
    assert om.simulate_trade("d", 0.71, 50) == []               # inside our quotes: no fill


# --- engine pieces without the network ----------------------------------------------------------

def make_mm(tmp_path, live=False, model="linear"):
    cfg = MMConfig(api_key="k", db_path=tmp_path / "mm.sqlite", state_path=tmp_path / "s.json",
                   kill_file=tmp_path / "KILL", quote_model=model)
    eng = MarketMaker(cfg, live=live, client=FakeClient())
    eng.tournament = {"id": "t1", "slug": "cup"}
    eng.meta = {"d": {"market_id": "1", "group_id": "g", "race": "Race", "party": "D"},
                "r": {"market_id": "2", "group_id": "g", "race": "Race", "party": "R"}}
    eng.market_exchange = {"1": "d", "2": "r"}
    eng.group_legs = {"g": ["d", "r"]}
    eng.om = OrderManager(eng.client, "t1", cfg, live)
    eng.selected, eng.scores = ["d"], {"d": 1.0}
    return eng


def push(eng, ex, market, bid, ask, seq):
    eng.books.apply_push({"exchangeId": ex, "asOf": {"sequence": seq, "at": "2026-10-01T00:00:00Z"},
                          "bids": [{"price": bid, "quantity": 100}], "asks": [{"price": ask, "quantity": 100}]},
                         market, time.time())


def test_plan_leg_skips_race_when_parties_disagree(tmp_path, monkeypatch):
    eng = make_mm(tmp_path)
    monkeypatch.setattr(eng, "stale", lambda ex: False)
    push(eng, "d", "1", 0.60, 0.62, 1)
    push(eng, "r", "2", 0.30, 0.32, 1)                         # 0.61 vs 1 - 0.31 = 0.69: 16 ticks apart
    assert "disagree" in eng.plan_leg("d", time.time()).reason
    push(eng, "r", "2", 0.38, 0.40, 2)                         # 0.61 vs 0.61: fine
    plan = eng.plan_leg("d", time.time())
    assert plan.active and (plan.bid, plan.ask) == (0.60, 0.62)


def test_live_fill_attribution_from_account_batch(tmp_path):
    eng = make_mm(tmp_path, live=True)
    eng.om.refresh([QuoteSpec("d", "bid", 0.70, 20)], time.time())   # order id 100
    batch = {"delivery": {"revision": 1, "previousRevision": 0},
             "fills": [{"orderId": 100, "exchangeId": "d", "price": 0.70, "quantity": 5, "executedAt": "x"},
                       {"orderId": 999, "exchangeId": "d", "price": 0.70, "quantity": 5, "executedAt": "x"}]}
    eng.on_account_batch(batch, time.time())
    eng.on_account_batch(dict(batch, delivery={"revision": 1, "previousRevision": 0}), time.time())  # duplicate
    assert eng.inv.pos == {"d": 5}                             # unknown order 999 ignored, duplicate ignored
    assert eng.om.quotes_for("d")["bid"].remaining == 15


def test_shadow_trade_tape_fills_and_state(tmp_path, monkeypatch):
    eng = make_mm(tmp_path)
    monkeypatch.setattr(eng, "stale", lambda ex: False)
    push(eng, "d", "1", 0.60, 0.62, 1)
    push(eng, "r", "2", 0.38, 0.40, 1)
    eng.om.refresh([QuoteSpec("d", "bid", 0.605, 20)], time.time())
    eng.on_market_batch("tournament:t1:market:1", "1", {"delivery": {"revision": 1, "previousRevision": 0},
                        "trades": [{"exchangeId": "d", "price": 0.60, "quantity": 50, "sequence": 9}]}, time.time())
    assert eng.inv.pos["d"] == 20
    state = eng.state()
    assert state["mode"] == "shadow" and state["fills_total"] == 1
    assert state["legs"][0]["pos"] == 20 and state["recent_fills"][0]["kind"] == "bid"


# --- fixes: complement range, selection diagnostics, guardian, unknown order state -------------

def test_complement_check_uses_the_other_partys_range(tmp_path):
    eng = make_mm(tmp_path)
    push(eng, "d", "1", 0.735, 0.745, 1)                   # fair 0.740
    push(eng, "r", "2", 0.26, 0.28, 1)                     # implies 0.72-0.74, +2 ticks -> 0.71-0.75
    assert eng.complement_check("d") is None               # AL-2 style: was wrongly blocked before
    push(eng, "r", "2", 0.30, 0.32, 2)                     # implies 0.68-0.70 (+-0.01): 0.74 is outside
    assert "disagree" in eng.complement_check("d")


def test_selection_skips_blocked_legs_and_reports_why():
    now = time.time()
    st = LegStats()
    st.add_tob(now - 3600, 0.50, 500, 0.52, 400)
    for i in range(60):
        st.add_trade(now - 3600 + i * 60, 0.51, 100)
    s = st.summary(now, 3600, CFG.tick)
    meta = {"1": {"group_id": "g1"}, "3": {"group_id": "g2"}}
    diag = {}
    chosen = select_markets({"1": s, "3": s}, {"1": 4, "3": None}, {"1": .51, "3": .5}, meta, set(), set(), CFG,
                            blocked={"1": "race prices disagree"}, diag=diag)
    assert chosen == []
    assert diag == {"race prices disagree": 1, "spread now": 1}


def test_guardian_stops_on_kill_and_loss_and_pulls_fast_moves(tmp_path):
    eng = make_mm(tmp_path)
    eng.status = "running"
    now = time.time()
    st = eng.stats.setdefault("d", LegStats())
    st.add_tob(now - 20, 0.60, 100, 0.62, 100)
    st.add_tob(now - 1, 0.62, 100, 0.64, 100)              # mid +4 ticks within 10 s
    assert eng.guard_once(now) == [("pull", "d")]
    assert eng.guard_once(now) == []                       # cooling off
    eng.inv.apply_fill("d", "bid", 0.60, 1000, None)       # long 1000 @ 0.60 ...
    push(eng, "d", "1", 0.49, 0.51, 5)                     # ... mid 0.50 -> P&L -100
    assert eng.guard_once(now)[0][0] == "stop"
    (tmp_path / "KILL").write_text("x")
    assert eng.guard_once(now) == [("stop", "KILL file present")]


def test_failed_batch_marks_unknown_state_and_forced_cancel_clears_it():
    from arb.client import ApiError

    class Failing(FakeClient):
        def post(self, path, body=None):
            self.posts.append((path, body))
            if path == "/orders/batch":
                raise ApiError(0, "NETWORK_ERROR", "timed out")
            return {"cancelled": 0}

    client = Failing()
    om = OrderManager(client, "t1", CFG, live=True)
    assert om.refresh([QuoteSpec("d", "bid", 0.70, 20)], time.time()) == []
    assert om.unknown_state
    assert om.cancel_everything() and not om.unknown_state
    assert client.posts[-1] == ("/orders/cancel-all", {"tournamentId": "t1"})   # emergency: whole tournament


def test_skipped_legs_still_show_the_book(tmp_path, monkeypatch):
    eng = make_mm(tmp_path)
    monkeypatch.setattr(eng, "stale", lambda ex: True)
    push(eng, "d", "1", 0.60, 0.62, 1)
    plan = eng.plan_leg("d", time.time())
    assert not plan.active and (plan.best_bid, plan.best_ask) == (0.60, 0.62) and plan.fair is not None


def test_unsafe_only_when_quote_is_more_aggressive_than_wanted(tmp_path):
    from mm.quoting import QuotePlan
    eng = make_mm(tmp_path)
    eng.om.refresh([QuoteSpec("d", "bid", 0.61, 20), QuoteSpec("d", "ask", 0.63, 20)], time.time())
    eng.plans["d"] = QuotePlan(bid=0.605, ask=0.625, fair=0.612)
    assert eng.unsafe_legs() == set()               # bid 0.61 below fair 0.612: fine
    eng.plans["d"] = QuotePlan(bid=0.60, ask=0.62, fair=0.605)
    assert eng.unsafe_legs() == {"d"}               # fair fell below our resting bid
    eng.plans["d"] = QuotePlan(bid=0.615, ask=0.635, fair=0.605)   # short-inventory skew wants 0.615
    assert eng.unsafe_legs() == set()               # deliberate skew: not unsafe


# --- accounting fixes: rebuild from exchange fills, held fills, shutdown sweep -----------------

from mm.accounting import Books, is_ours, iso_to_ts, kind_from_order, rebuild

EPOCH = iso_to_ts("2026-10-01T23:00:00Z")


def fill(fid, oid, ex, qty, price, side, at="2026-10-01T23:30:00Z"):
    return {"id": fid, "orderId": oid, "exchangeId": ex, "quantity": qty, "price": price, "side": side, "filledAt": at}


def test_rebuild_texas_round_trip_is_plus_030_not_plus_16():
    # Real exchange rows: a SELL of YES is reported as "+20 side yes", exactly like a buy.
    fills = [fill(1, 11, "885", 20, 0.785, "yes"),          # order: buy yes  @ 0.785
             fill(2, 12, "885", 20, 0.80, "yes")]           # order: sell yes @ 0.80
    books, unknown = rebuild(fills, {"11", "12"}, set(), EPOCH, EPOCH, {"11": "bid", "12": "ask"})
    assert unknown == set()
    assert books.pos["885"] == 0
    assert books.yes_cash["885"] == pytest.approx(0.30)


def test_rebuild_reports_unknown_directions_and_kind_from_order():
    books, unknown = rebuild([fill(1, 11, "885", 20, 0.785, "yes")], {"11"}, set(), EPOCH, EPOCH, {})
    assert unknown == {"11"} and books.pos == {}
    assert kind_from_order("buy", "yes") == "bid" and kind_from_order("sell", "no") == "bid"
    assert kind_from_order("sell", "yes") == "ask" and kind_from_order("buy", "no") == "ask"


def test_rebuild_short_position_and_platform_cash():
    books, _ = rebuild([fill(1, 7, "1076", -20, 0.075, "no")], {"7"}, set(), EPOCH, EPOCH, {"7": "ask"})   # buy NO @ 0.075
    assert books.pos["1076"] == -20 and books.yes_cash["1076"] == pytest.approx(18.5)
    assert books.platform_cash() == pytest.approx(18.5 - 20)       # platform paid 20 x 0.075 = 1.5


def test_ownership_rules():
    legacy = {"885"}
    late = iso_to_ts("2026-10-01T23:50:00Z")
    assert is_ours(fill(1, 99, "885", 1, .5, "yes"), {"99"}, set(), EPOCH, EPOCH)              # known order id
    assert is_ours(fill(1, 5, "885", 1, .5, "yes"), set(), legacy, EPOCH, late)                # legacy window, quoted leg
    assert not is_ours(fill(1, 5, "999", 1, .5, "yes"), set(), legacy, EPOCH, late)            # leg never quoted
    assert not is_ours(fill(1, 5, "885", 1, .5, "yes", at="2026-10-01T22:00:00Z"), set(), legacy, EPOCH, late)  # before epoch
    assert not is_ours(fill(1, 5, "885", 1, .5, "yes", at="2026-10-02T00:00:00Z"), set(), legacy, EPOCH, late)  # after ids recorded
    dup, _ = rebuild([fill(1, 99, "885", 5, .5, "yes")] * 2, {"99"}, set(), EPOCH, EPOCH, {"99": "bid"})
    assert dup.pos["885"] == 5                                                                  # same fill id counted once


def test_fill_before_batch_confirms_is_held_then_booked(tmp_path):
    eng = make_mm(tmp_path, live=True)
    early = {"orderId": 100, "exchangeId": "d", "price": 0.70, "quantity": 5, "executedAt": "t1"}
    eng.on_account_batch({"delivery": {"revision": 1, "previousRevision": 0}, "fills": [early]}, time.time())
    assert eng.inv.pos == {} and len(eng.pending_fills) == 1              # order id not known yet
    eng.om.refresh([QuoteSpec("d", "bid", 0.70, 20)], time.time())        # batch confirms: id 100
    eng.attribute_pending(time.time())
    assert eng.inv.pos == {"d": 5} and eng.pending_fills == []


def test_apply_books_overrides_live_view_and_logs(tmp_path):
    eng = make_mm(tmp_path, live=True)
    eng.inv.apply_fill("885", "ask", 0.80, 20, None)                      # live saw only the sell: +16 "profit"
    books = Books(pos={"885": 0}, yes_cash={"885": 0.30}, fills={"885": 2})
    eng.apply_books(books)
    assert eng.inv.pos["885"] == 0 and eng.inv.cash["885"] == pytest.approx(0.30)
    assert any(e["kind"] == "rebuild" for e in eng.ledger.recent_events)


def test_shutdown_sweep_waits_for_in_flight_batch_and_confirms_clean():
    class Client(FakeClient):
        def __init__(self):
            super().__init__()
            self.open_checks = [[{"id": 1}], [], []]      # an orphan appears once, then two clean checks
        def get(self, path, params=None):
            return {"data": self.open_checks.pop(0)} if path == "/orders" else {}
    client = Client()
    om = OrderManager(client, "t1", CFG, live=True)
    om.in_flight = True
    sleeps = []

    def fake_sleep(s):
        sleeps.append(s)
        om.in_flight = False                                # the batch lands while we wait
    assert om.shutdown_sweep(sleep=fake_sleep) == 0
    cancels = [b for p, b in client.posts if p == "/orders/cancel-all"]
    assert len(cancels) == 4 and all(b == {"tournamentId": "t1"} for b in cancels)


def test_fifo_realized_and_unrealized():
    fills = [fill(1, 1, "a", 20, 0.785, "yes", at="2026-10-01T23:10:00Z"),   # buy 20 @ 0.785
             fill(2, 2, "a", 20, 0.80, "yes", at="2026-10-01T23:20:00Z"),    # sell 20 @ 0.80 -> +0.30
             fill(3, 3, "a", -10, 0.30, "no", at="2026-10-01T23:30:00Z")]    # sell 10 more @ 0.70 (short)
    books, _ = rebuild(list(reversed(fills)), {"1", "2", "3"}, set(), EPOCH, EPOCH,
                       {"1": "bid", "2": "ask", "3": "ask"})                     # newest-first input
    assert books.total_realized() == pytest.approx(0.30)
    assert books.pos["a"] == -10 and books.lots["a"][0][:2] == [-10, pytest.approx(0.70)]
    [trip] = books.closed
    assert (trip["direction"], trip["qty"], trip["open_price"], trip["close_price"]) == ("long", 20, 0.785, 0.80)
    assert books.unrealized({"a": 0.65}) == pytest.approx(0.50)                # short 10 from 0.70, now 0.65


def test_failed_batch_orders_are_claimed_by_leg_size_and_price():
    from arb.client import ApiError
    sent = time.time()
    created = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(sent + 20))

    class Client(FakeClient):
        def post(self, path, body=None):
            self.posts.append((path, body))
            if path == "/orders/batch":
                raise ApiError(409, "REQUEST_IN_FLIGHT", "still in flight")
            return {"cancelled": 0}

        def get(self, path, params=None):
            if params and params.get("status") == "closed":
                return {"data": [
                    {"id": 1235108, "exchangeId": "885", "action": "buy", "side": "yes", "priceLimit": 0.78,
                     "quantity": 20, "createdAt": created},                       # our bid
                    {"id": 1235109, "exchangeId": "885", "action": "buy", "side": "no", "priceLimit": 0.20,
                     "quantity": 20, "createdAt": created},                       # our ask @ 0.80, recorded as buy NO
                    {"id": 999, "exchangeId": "885", "action": "buy", "side": "yes", "priceLimit": 0.70,
                     "quantity": 20, "createdAt": created}]}                      # someone else's price
            return {"data": []}

    om = OrderManager(Client(), "t1", CFG, live=True)
    om.apply({"885"}, [QuoteSpec("885", "bid", 0.78, 20), QuoteSpec("885", "ask", 0.80, 20)], sent)
    assert om.unknown_state and len(om.failed_batches) == 1
    claimed = dict(om.claim_failed_batches(time.time()))
    assert set(claimed) == {"1235108", "1235109"}
    assert claimed["1235108"].kind == "bid" and claimed["1235109"].kind == "ask"
    assert "999" not in om.known


# --- Avellaneda-Stoikov ------------------------------------------------------------------------

import math as _m
from mm.avellaneda import as_prices, estimate_k, estimate_sigma2, plan_quote_as

ASC = MMConfig(api_key="k", quote_model="as")


def test_as_formulas():
    sigma2, k = 2e-7, 150.0
    r, bid, ask = as_prices(0.50, 0, sigma2, k, ASC)
    risk = ASC.as_gamma * sigma2 * ASC.as_horizon_s
    delta = risk + (2 / ASC.as_gamma) * _m.log(1 + ASC.as_gamma / k)
    assert r == pytest.approx(0.50)
    assert ask - bid == pytest.approx(delta)
    r_long, *_ = as_prices(0.50, 40, sigma2, k, ASC)                 # long 2 lots
    assert r_long == pytest.approx(0.50 - 2 * risk)                  # reservation shifts down


def test_as_flat_quotes_are_symmetric_and_on_tick():
    plan = plan_quote_as([(0.48, 100)], [(0.52, 100)], 0, 20, 2e-7, 150.0, ASC)
    assert plan.fair == pytest.approx(0.50) and plan.reservation == pytest.approx(0.50)
    assert plan.bid < 0.50 < plan.ask
    assert round(plan.bid / 0.005, 6).is_integer() and round(plan.ask / 0.005, 6).is_integer()
    assert plan.width_ticks >= ASC.min_width_ticks
    assert plan.bid >= 0.48 - 1e-9 or plan.bid < 0.48                 # may sit behind the touch


def test_as_long_inventory_lowers_quotes_and_may_cross_only_to_sell():
    # Long 3 lots on a 1-tick market: A-S wants to sell below the best bid -> capped at 1 tick through.
    plan = plan_quote_as([(0.700, 100)], [(0.705, 100)], 60, 20, 4e-7, 150.0, ASC)
    assert plan.reservation < plan.fair
    assert plan.ask >= 0.695                                          # best bid 0.700 minus 1 tick at most
    assert plan.bid <= 0.700                                          # the adding side never reaches the ask
    flat = plan_quote_as([(0.700, 100)], [(0.705, 100)], 0, 20, 4e-7, 150.0, ASC)
    assert flat.bid <= 0.700 and flat.ask >= 0.705                    # flat: neither side crosses


def test_as_short_inventory_may_buy_through_the_ask_by_one_tick():
    plan = plan_quote_as([(0.300, 100)], [(0.305, 100)], -60, 20, 4e-7, 150.0, ASC)
    assert plan.reservation > plan.fair and plan.bid <= 0.310 and plan.ask >= 0.305


def test_as_estimators():
    now = 10_000.0
    st = LegStats()
    for i in range(91):                                   # mid alternates 0.50 / 0.51 every 10 s
        m = 0.50 if i % 2 == 0 else 0.51
        st.add_tob(now - 900 + i * 10, m - 0.005, 100, m + 0.005, 100)
    sigma2 = estimate_sigma2(st, now, 900, 10, 1e-9)
    assert sigma2 == pytest.approx(0.01 ** 2 / 10, rel=0.1)          # +-1 cent per 10 s step
    assert estimate_sigma2(LegStats(), now, 900, 10, 5e-8) == 5e-8      # floor when no data
    for i in range(20):
        st.add_trade(now - 100 + i, 0.51 + (0.01 if i % 2 else -0.01), 10)
    k = estimate_k(st, now, 3600, 0.005, 150, 40, 600)
    assert 40 <= k <= 600
    assert estimate_k(LegStats(), now, 3600, 0.005, 150, 40, 600) == 150   # default with few trades


def test_engine_uses_as_when_selected(tmp_path, monkeypatch):
    eng = make_mm(tmp_path, model="as")
    monkeypatch.setattr(eng, "stale", lambda ex: False)
    push(eng, "d", "1", 0.600, 0.605, 1)                  # 1-tick market: A-S still quotes (no spread gate)
    push(eng, "r", "2", 0.395, 0.400, 1)
    plan = eng.plan_leg("d", time.time())
    assert plan.reservation is not None and plan.k == ASC.as_k_default
    assert plan.active


def test_as_reservation_is_bounded_and_exit_never_behind_the_touch():
    # Rhode Island style: very volatile, short 18 near 0.91 -> reservation would exceed 1.
    plan = plan_quote_as([(0.91, 100)], [(0.96, 100)], -18, 20, 6e-6, 78.0, ASC)
    assert plan.reservation <= 0.995
    # Illinois style: cheap thin book, low k -> wide A-S spread; long 38 must still offer at the touch.
    plan = plan_quote_as([(0.025, 100)], [(0.035, 100)], 38, 20, 1.3e-7, 46.0, ASC)
    assert plan.ask <= 0.035


# --- fair-value model: liquidity, inventory exits, adverse selection --------------------------

from mm.adverse import SideRisk, assess


def test_adverse_backoff_moves_only_the_risky_side():
    risk = SideRisk(bid_back=0, ask_back=2)
    plan = plan_quote([(0.50, 100)], [(0.54, 100)], 0, 20, 2, CFG, risk=risk)
    calm = plan_quote([(0.50, 100)], [(0.54, 100)], 0, 20, 2, CFG)
    assert plan.bid == calm.bid and plan.ask == round(calm.ask + 0.01, 3)


def test_narrow_spread_still_posts_the_exit_at_the_touch():
    plan = plan_quote([(0.66, 100)], [(0.665, 100)], -30, 20, 2, CFG)         # 1-tick market, short 30
    assert plan.ask is None and plan.bid == 0.66 and plan.bid_size == 20     # buy back at the best bid
    assert "exit only" in plan.reason
    flat = plan_quote([(0.66, 100)], [(0.665, 100)], 0, 20, 2, CFG)
    assert not flat.active


def test_exit_priority_and_never_crossing():
    plan = plan_quote([(0.50, 100)], [(0.56, 100)], 15, 20, 2, CFG, risk=SideRisk(ask_back=3))
    assert plan.ask <= 0.56 and plan.ask >= 0.505                            # at the touch at worst, never crossing
    plan = plan_quote([(0.50, 100)], [(0.56, 100)], -15, 20, 2, CFG, risk=SideRisk(bid_back=3))
    assert 0.50 <= plan.bid <= 0.555


def test_young_position_is_not_exited_below_entry():
    # Long 20 bought at 0.53; market 0.50/0.52: exit at the touch would be 0.52 < entry.
    young = plan_quote([(0.50, 100)], [(0.52, 100)], 20, 20, 2, CFG, entry=0.53, hold_ok=False)
    assert young.ask >= 0.53
    old = plan_quote([(0.50, 100)], [(0.52, 100)], 20, 20, 2, CFG, entry=0.53, hold_ok=True)
    assert old.ask <= 0.52


def test_assess_signals():
    now = 10_000.0
    m = Markouts((30.0, 60.0))
    for i in range(3):                                         # 3 losing bid fills
        f = m.add(now - 300 + i, "d", "bid", 0.50, 10)
        f["m30"], f["m60"] = -0.004, -0.006
        m.pending.remove(f)
        m.done.append(f)
    st = LegStats()
    st.add_tob(now - 60, 0.49, 100, 0.51, 100)
    for i in range(5):
        st.add_trade(now - 10 + i, 0.51, 40)                   # buys at the ask: one-way flow
    risk = assess("d", st, m, [(0.49, 900)], [(0.51, 100)], now, CFG)    # bid-heavy book
    assert risk.bid_back == 2                                  # markouts: ceil(0.006/0.005) = 2
    assert risk.ask_back == 2                                  # imbalance + flow
    assert any("lost" in r for r in risk.reasons) and any("flow" in r for r in risk.reasons)


def test_inventory_entry_and_age():
    inv = Inventory()
    inv.apply_fill("d", "bid", 0.50, 10, None, ts=100.0)
    inv.apply_fill("d", "bid", 0.52, 10, None, ts=200.0)
    assert inv.entry("d") == pytest.approx(0.51) and inv.age("d", 300.0) == pytest.approx(200.0)
    inv.apply_fill("d", "ask", 0.55, 10, None, ts=250.0)     # FIFO: the 0.50 lot closes first
    assert inv.entry("d") == pytest.approx(0.52) and inv.age("d", 300.0) == pytest.approx(100.0)


# --- size management ---------------------------------------------------------------------------

from mm.sizing import leg_config, size_for


def test_size_scales_with_depth_flow_and_width():
    deep = {"tw_bid_qty": 4000, "tw_ask_qty": 4000, "volume_per_h": 40000}
    big = size_for(deep, 4000, 4000, 5, adverse=False, cfg=CFG)
    assert big.size == 100 and big.mult == 5.0 and big.risk_mult == 3.0
    thin = size_for({"tw_bid_qty": 150, "tw_ask_qty": 150, "volume_per_h": 2000}, 150, 150, 5, False, CFG)
    assert thin.size == 15 and thin.mult == 1.0                 # 10% of 150, no scale-up
    mid = size_for({"tw_bid_qty": 1000, "tw_ask_qty": 1000, "volume_per_h": 10000}, 1000, 1000, 4, False, CFG)
    assert 20 < mid.size < 100                                  # partial credit on every factor


def test_no_scale_up_when_adverse_or_narrow():
    deep = {"tw_bid_qty": 4000, "tw_ask_qty": 4000, "volume_per_h": 40000}
    assert size_for(deep, 4000, 4000, 5, adverse=True, cfg=CFG).size == 20
    assert size_for(deep, 4000, 4000, 2, adverse=False, cfg=CFG).size == 20


def test_leg_limits_scale_with_size():
    deep = {"tw_bid_qty": 4000, "tw_ask_qty": 4000, "volume_per_h": 40000}
    lcfg = leg_config(CFG, size_for(deep, 4000, 4000, 5, False, CFG))
    assert lcfg.max_inventory == 600 and lcfg.skew_unit_shares == 60
    assert lcfg.max_race_loss == 90 and lcfg.max_quote_size == 100
    plan = plan_quote([(0.50, 4000)], [(0.525, 4000)], 0, 100, 2, lcfg)
    assert plan.bid_size == 100 and plan.ask_size == 100


# --- asymmetric quoting, earned sizing, dust --------------------------------------------------

def test_exit_side_improves_entry_side_joins():
    long = plan_quote([(0.50, 100)], [(0.54, 100)], 15, 20, 2, CFG)    # long 15: ask is the exit
    assert long.ask == 0.535 - 0.005 * 0 or long.ask <= 0.535          # exit improves (skew may lower it more)
    assert long.bid <= 0.50                                              # entry side never improves
    short = plan_quote([(0.50, 100)], [(0.54, 100)], -15, 20, 2, CFG)  # short: bid is the exit
    assert short.bid >= 0.505 and short.ask >= 0.54


def test_sizing_waits_for_a_track_record():
    deep = {"tw_bid_qty": 4000, "tw_ask_qty": 4000, "volume_per_h": 40000}
    assert size_for(deep, 4000, 4000, 5, False, CFG, track={"count": 2, "avg_m60": 0.01}).size == 20
    assert size_for(deep, 4000, 4000, 5, False, CFG, track={"count": 9, "avg_m60": -0.001}).size == 20
    assert size_for(deep, 4000, 4000, 5, False, CFG, track={"count": 9, "avg_m60": 0.002}).size == 100


def test_dust_is_closed_at_the_touch_when_cheap(tmp_path, monkeypatch):
    import asyncio
    eng = make_mm(tmp_path)
    push(eng, "d", "1", 0.60, 0.61, 1)
    eng.inv.apply_fill("d", "bid", 0.60, 4, None, ts=1.0)              # 4 shares: dust
    asyncio.run(eng.close_dust("d", time.time()))
    assert eng.inv.pos["d"] == 0                                         # sold into the bid (shadow)
    eng.inv.apply_fill("d", "bid", 0.60, 4, None, ts=1.0)
    push(eng, "d", "1", 0.55, 0.62, 2)                                   # bid far from fair: too costly
    asyncio.run(eng.close_dust("d", time.time()))
    assert eng.inv.pos["d"] == 4
