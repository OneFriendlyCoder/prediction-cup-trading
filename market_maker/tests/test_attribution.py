"""Which fills belong to the market maker when other strategies trade the same legs."""
import json
import sqlite3

import mm  # noqa: F401  (sys.path for arb)
from mm.accounting import is_ours, iso_to_ts, rebuild, sync_fills
from mm.engine import foreign_order_ids
from mm.ledger import Ledger

EPOCH = iso_to_ts("2026-10-01T23:00:00Z")
T0 = iso_to_ts("2026-10-02T06:00:00Z")          # our first saved order (end of the legacy window)


def fill(fid, oid, ex, qty, price, side, at):
    return {"id": str(fid), "orderId": str(oid), "exchangeId": ex, "quantity": qty, "price": price,
            "side": side, "filledAt": at}


def test_mixed_history_on_one_leg():
    at = "2026-10-03T03:00:00Z"
    fills = [
        fill(1, 11, "885", 20, 0.40, "yes", at),        # our quote (known id) -> ours
        fill(2, 900, "885", -50, 0.59, "no", at),       # arb engine set leg (foreign) -> not ours
        fill(3, 901, "885", -30, 0.58, "no", at),       # value bet (foreign) -> not ours
        fill(4, 902, "885", -10, 0.58, "no", at),       # unknown order, no recent quote of ours -> not ours
    ]
    books, unknown = rebuild(fills, {"11"}, {"885"}, EPOCH, T0, {"11": "bid"},
                             foreign={"900", "901"}, anchors={"885": [T0]})
    assert books.pos == {"885": 20} and not unknown


def test_orphan_fill_counts_only_shortly_after_our_live_order():
    placed = iso_to_ts("2026-10-02T08:00:00Z")
    anchors = {"885": [placed]}
    near = fill(1, 77, "885", 5, .5, "yes", "2026-10-02T08:04:00Z")   # 4 min after our order
    far = fill(2, 78, "885", 5, .5, "yes", "2026-10-02T09:00:00Z")    # an hour later
    other = fill(3, 79, "999", 5, .5, "yes", "2026-10-02T08:04:00Z")  # a leg we never ordered on
    assert is_ours(near, set(), set(), EPOCH, T0, anchors=anchors)
    assert not is_ours(far, set(), set(), EPOCH, T0, anchors=anchors)
    assert not is_ours(other, set(), set(), EPOCH, T0, anchors=anchors)
    assert not is_ours(near, set(), set(), EPOCH, T0, foreign={"77"}, anchors=anchors)  # foreign wins


def test_legacy_window_still_counts_but_not_foreign_orders():
    early = "2026-10-02T02:00:00Z"                      # before our first saved order id
    assert is_ours(fill(1, 5, "885", 1, .5, "yes", early), set(), {"885"}, EPOCH, T0)
    assert not is_ours(fill(1, 5, "885", 1, .5, "yes", early), set(), {"885"}, EPOCH, T0, foreign={"5"})
    assert not is_ours(fill(1, 5, "885", 1, .5, "yes", "2026-10-03T02:00:00Z"), set(), {"885"}, EPOCH, T0)


def test_foreign_order_ids_reads_other_ledgers(tmp_path):
    arb = tmp_path / "arb.sqlite"
    c = sqlite3.connect(arb)
    c.execute("CREATE TABLE executions (id INTEGER PRIMARY KEY, response_json TEXT)")
    c.execute("INSERT INTO executions (response_json) VALUES (?)", (json.dumps([{"orderId": 1}, {"orderId": "2"}]),))
    c.execute("CREATE TABLE manual_orders (order_id TEXT PRIMARY KEY, ts REAL)")
    c.execute("INSERT INTO manual_orders VALUES ('3', 0)")
    c.commit(); c.close()
    vb = tmp_path / "vb.sqlite"
    c = sqlite3.connect(vb)
    c.execute("CREATE TABLE orders (order_id TEXT PRIMARY KEY, mode TEXT)")
    c.executemany("INSERT INTO orders VALUES (?, ?)", [("4", "live"), ("shadow-x", "shadow")])
    c.commit(); c.close()
    assert foreign_order_ids([arb, vb, tmp_path / "missing.sqlite"]) == {"1", "2", "3", "4"}


class FakeClient:
    """Pages fills newest first; optional exchangeId filter."""

    def __init__(self, fills):
        self.fills = sorted(fills, key=lambda f: f["filledAt"], reverse=True)
        self.calls = []

    def get(self, path, params):
        self.calls.append(dict(params))
        rows = [f for f in self.fills if "exchangeId" not in params or f["exchangeId"] == params["exchangeId"]]
        start = int(params.get("cursor") or 0)
        page = rows[start:start + params["limit"]]
        more = start + params["limit"] < len(rows)
        return {"data": page, "pagination": {"hasMore": more, "nextCursor": str(start + params["limit"]) if more else None}}


def test_sync_backfills_quoted_legs_then_only_new_fills(tmp_path):
    led = Ledger(tmp_path / "mm.sqlite")
    history = [fill(i, i, "885" if i % 2 else "777", 1, .5, "yes", f"2026-10-02T0{i % 10}:00:00Z") for i in range(1, 10)]
    client = FakeClient(history)
    added = sync_fills(client, "cup", led, {"885"}, EPOCH, page=2)
    assert added == 5 and all(c.get("exchangeId") == "885" for c in client.calls)   # leg 777 never read
    assert led.backfilled_exchanges() == {"885"}

    client.fills.insert(0, fill(99, 99, "777", 1, .5, "yes", "2099-01-01T00:00:00Z"))  # a brand-new fill
    client.calls.clear()
    added = sync_fills(client, "cup", led, {"885"}, EPOCH, page=2)
    assert added == 1 and len(client.calls) == 1 and "exchangeId" not in client.calls[0]
    assert {f["id"] for f in led.cached_fills(EPOCH)} >= {"99", "1", "3"}
