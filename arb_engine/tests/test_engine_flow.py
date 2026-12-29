"""End-to-end engine cycles against a fake API: a two-party race split into two markets."""
import pytest

from arb.client import ApiError
from arb.engine import Engine
from arb.ledger import Ledger
from tests.helpers import FakeClient, make_config

MARKETS = [
    {"id": "10", "title": "Will the Republican Party win the Kansas Senate?", "status": "open",
     "isComposite": False, "settlementDate": "2030-01-01T00:00:00Z",
     "exchanges": [{"id": "100", "option": "YES"}]},
    {"id": "11", "title": "Will the Democratic Party win the Kansas Senate?", "status": "open",
     "isComposite": False, "settlementDate": "2030-01-01T00:00:00Z",
     "exchanges": [{"id": "101", "option": "YES"}]},
]


def nodes(winner):
    return {"root": {"node_type": "contract", "contract_type": "Election Outcome",
                     "contract_details": {"raceId": "77", "stageId": "1",
                                          "raceName": "U.S. Senate Kansas", "winnerName": winner,
                                          "resolutionType": "Party Winner"}}}


# R YES bid 0.71, D YES bid 0.30 -> all_no edge 0.01: NO R at 0.29 + NO D at 0.70 = 0.99, pays 1.
BOOK_R = {"exchangeId": "100", "bids": [{"price": 0.71, "quantity": 100}],
          "asks": [{"price": 0.72, "quantity": 100}]}
BOOK_D = {"exchangeId": "101", "bids": [{"price": 0.30, "quantity": 100}],
          "asks": [{"price": 0.31, "quantity": 100}]}
QUOTES = {"data": [{"exchangeId": "100", "bestBid": 0.71, "bestAsk": 0.72},
                   {"exchangeId": "101", "bestBid": 0.30, "bestAsk": 0.31}]}


def routes(extra=None):
    base = {
        ("GET", "/tournaments"): {"data": [{"id": "t1", "slug": "cup", "name": "Predictions Cup"}]},
        ("GET", "/tournaments/cup"): {"id": "t1", "slug": "cup", "name": "Predictions Cup",
                                      "myBalance": 100_000},
        ("GET", "/markets"): {"data": MARKETS, "pagination": {"hasMore": False}},
        ("GET", "/markets/10/nodes"): nodes("Republican Party"),
        ("GET", "/markets/11/nodes"): nodes("Democratic Party"),
        ("GET", "/exchanges/prices"): QUOTES,
        ("GET", "/exchanges/100/orderbook"): BOOK_R,
        ("GET", "/exchanges/101/orderbook"): BOOK_D,
        ("GET", "/orders"): {"data": []},
    }
    base.update(extra or {})
    return base


def filled_leg(order_id, qty, cost, open_=False):
    return {"orderId": order_id, "open": open_, "quantityTraded": qty, "totalCost": cost}


def engine_for(client, tmp_path, **cfg):
    config = make_config(max_sets=10, kill_file=tmp_path / "KILL",
                         details_cache=tmp_path / "details.json", **cfg)
    return Engine(config, client, Ledger(":memory:"), clock=lambda: 1000.0, sleep=lambda s: None)


def test_paper_mode_never_sends_orders(tmp_path):
    client = FakeClient(routes())
    [result] = engine_for(client, tmp_path).scan_once(live=False)
    assert result.decision == "paper"
    assert result.group.group_id == "race:77:1"
    assert result.available.qty == 100 and result.sized.qty == 10
    assert not [c for c in client.calls if c[0] == "POST"]


def test_contract_details_are_cached(tmp_path):
    engine_for(FakeClient(routes()), tmp_path).scan_once(live=False)
    client2 = FakeClient(routes())
    engine_for(client2, tmp_path).scan_once(live=False)
    assert not client2.calls_to("GET", "/markets/10/nodes")


def test_no_candidates_means_no_book_reads(tmp_path):
    flat = {"data": [{"exchangeId": "100", "bestBid": 0.70, "bestAsk": 0.71},
                     {"exchangeId": "101", "bestBid": 0.30, "bestAsk": 0.31}]}
    client = FakeClient(routes({("GET", "/exchanges/prices"): flat}))
    assert engine_for(client, tmp_path).scan_once(live=True) == []
    assert not client.calls_to("GET", "/exchanges/100/orderbook")


def scripted_multi_leg(*responses):
    """Each call returns the next list of leg results; records request bodies."""
    queue, bodies = list(responses), []

    def handler(body):
        bodies.append(body)
        return {"results": [{"index": i, "data": d} for i, d in enumerate(queue.pop(0))]}
    return handler, bodies


def legs_of(body):
    return [(l["exchangeId"], l["side"], l["action"], l["quantity"], l["price"]) for l in body["legs"]]


def test_full_fill_legs_in_cheapest_first(tmp_path):
    handler, bodies = scripted_multi_leg([filled_leg(1, 10, 2.9)], [filled_leg(2, 10, 7.0)])
    client = FakeClient(routes({("POST", "/orders/multi-leg"): handler}))
    [result] = engine_for(client, tmp_path).scan_once(live=True)

    assert len(bodies) == 2
    assert all(b["idempotencyKey"].startswith("arb-") and "relationshipConstraint" not in b for b in bodies)
    assert legs_of(bodies[0]) == [("100", "no", "buy", 10, 0.29)]     # cheapest NO alone first
    assert legs_of(bodies[1]) == [("101", "no", "buy", 10, 0.70)]
    assert all(l["tournamentId"] == "t1" for b in bodies for l in b["legs"])
    assert result.outcome.status == "filled"
    assert result.outcome.sets == 10
    assert result.outcome.expected_pnl == pytest.approx(0.1)
    assert not client.calls_to("POST", "/orders/cancel-all")


def test_first_leg_miss_means_no_exposure(tmp_path):
    handler, bodies = scripted_multi_leg([filled_leg(1, 0, 0, open_=True)])
    client = FakeClient(routes({
        ("POST", "/orders/multi-leg"): handler,
        ("POST", "/orders/cancel-all"): {"cancelled": 1},
        ("GET", "/orders/1/fills"): {"totalQuantityFilled": 0, "avgFillPrice": None},
    }))
    engine = engine_for(client, tmp_path)
    [result] = engine.scan_once(live=True)
    assert len(bodies) == 1                                   # second leg never sent
    assert client.calls_to("POST", "/orders/cancel-all") == [{"exchangeId": "100", "tournamentId": "t1"}]
    assert result.outcome.status == "nothing_filled"
    assert "race:77:1" not in engine.state.blocked


def test_partial_first_leg_sizes_the_rest(tmp_path):
    handler, bodies = scripted_multi_leg([filled_leg(1, 4, 1.16)], [filled_leg(2, 4, 2.8)])
    client = FakeClient(routes({("POST", "/orders/multi-leg"): handler}))
    [result] = engine_for(client, tmp_path).scan_once(live=True)
    assert legs_of(bodies[1]) == [("101", "no", "buy", 4, 0.70)]
    assert result.outcome.status == "filled" and result.outcome.sets == 4


def test_second_leg_partial_is_cancelled_and_completed(tmp_path):
    handler, bodies = scripted_multi_leg(
        [filled_leg(1, 10, 2.9)],
        [filled_leg(2, 4, 2.8, open_=True)],
        [filled_leg(3, 6, 4.2)],
    )
    client = FakeClient(routes({
        ("POST", "/orders/multi-leg"): handler,
        ("POST", "/orders/cancel-all"): {"cancelled": 1},
        # avgFillPrice is YES-denominated per the docs: NO cost 0.70 -> YES price 0.30.
        ("GET", "/orders/2/fills"): {"totalQuantityFilled": -4, "avgFillPrice": 0.30},
    }))
    [result] = engine_for(client, tmp_path).scan_once(live=True)

    assert client.calls_to("POST", "/orders/cancel-all") == [{"exchangeId": "101", "tournamentId": "t1"}]
    assert legs_of(bodies[2]) == [("101", "no", "buy", 6, 0.70)]
    assert result.outcome.status == "repaired"
    assert result.outcome.sets == 10
    assert result.outcome.expected_pnl == pytest.approx(10 - 2.9 - 2.8 - 4.2)


def test_unknown_submit_blocks_group(tmp_path):
    def multi_leg(body):
        raise ApiError(502, "ORDER_STATUS_UNKNOWN", "engine did not confirm")

    client = FakeClient(routes({("POST", "/orders/multi-leg"): multi_leg}))
    engine = engine_for(client, tmp_path)
    [result] = engine.scan_once(live=True)
    assert result.outcome.status == "unknown"
    assert "race:77:1" in engine.state.blocked


def test_own_resting_orders_on_a_leg_block_trading(tmp_path):
    client = FakeClient(routes({("GET", "/orders"): {"data": [{"id": 99, "exchangeId": "101"}]}}))
    [result] = engine_for(client, tmp_path).scan_once(live=True)
    assert result.decision == "skip" and "self-trade" in result.reason


def test_kill_file_blocks_trading(tmp_path):
    (tmp_path / "KILL").write_text("x")
    client = FakeClient(routes())
    [result] = engine_for(client, tmp_path).scan_once(live=True)
    assert result.reason == "kill switch active"


def test_crash_during_execution_blocks_group(tmp_path):
    def multi_leg(body):
        raise RuntimeError("unexpected response shape")

    client = FakeClient(routes({("POST", "/orders/multi-leg"): multi_leg}))
    engine = engine_for(client, tmp_path)
    engine.scan_once(live=True)
    assert "crashed" in engine.state.blocked["race:77:1"]


def test_repair_loss_is_capped_by_trade_size(tmp_path):
    # First leg (R) fills 10; second (D) fills 0 and the D book has moved: NO-D now costs 0.90.
    handler, bodies = scripted_multi_leg([filled_leg(1, 10, 2.9)], [filled_leg(2, 0, 0, open_=True)])
    expensive_d = {"exchangeId": "101", "bids": [{"price": 0.10, "quantity": 100}],
                   "asks": [{"price": 0.95, "quantity": 100}]}
    books = iter([BOOK_D, expensive_d])
    client = FakeClient(routes({
        ("POST", "/orders/multi-leg"): handler,
        ("POST", "/orders/cancel-all"): {"cancelled": 1},
        ("GET", "/orders/2/fills"): {"totalQuantityFilled": 0, "avgFillPrice": None},
        ("GET", "/exchanges/101/orderbook"): lambda params: next(books),
        # Unwinding R sells NO-R into YES asks on R; make them terrible too.
        ("GET", "/exchanges/100/orderbook"): {"exchangeId": "100",
            "bids": [{"price": 0.71, "quantity": 100}], "asks": [{"price": 0.99, "quantity": 100}]},
    }))
    # 2% of a 9.90 trade = 0.198, far below 0.5% of 100,000 cash.
    [result] = engine_for(client, tmp_path).scan_once(live=True)
    assert len(bodies) == 2
    assert result.outcome.status == "unbalanced"
    assert "cap 0.20" in result.outcome.detail


def test_stop_request_skips_remaining_trades(tmp_path):
    client = FakeClient(routes())
    engine = engine_for(client, tmp_path)
    engine.request_stop()
    assert engine.scan_once(live=True) == []
    assert not client.calls_to("POST", "/orders/multi-leg")
