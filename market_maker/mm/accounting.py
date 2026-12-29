"""Authoritative market-maker accounting, rebuilt from the exchange's own fill history.

Live fill messages can be missed: a quote can fill while its (slow) batch is still being
placed, before we know its order id. So every minute we rebuild the market maker's inventory
AND cash from GET /tournaments/{slug}/portfolio/fills, keeping only fills that belong to us:

  never ours: the order id is in the arb engine's or the value bettor's ledger (foreign)
  ours = fill.orderId is in our orders table (every quote id we were ever told about)
       OR (legacy) the fill is on a leg we quoted, at/after mm_epoch, and before our orders
          table started recording ids. This covers the sessions before order ids were saved,
          when the arb engine was stopped. (Manual trades in that window on those legs would also count.)
       OR (orphan) an unknown order on a leg where we placed a live order shortly before
          (an abandoned batch can create orders whose ids we never learn)

Fill history is cached locally (fill_cache table): the first sync pages each quoted leg's fills
(GET .../portfolio/fills?exchangeId=), later syncs only page the newest tournament-wide fills.

Fill rows: quantity is signed by OUTCOME SIDE (+ for a YES fill, - for a NO fill), NOT by
direction: selling 20 YES shows as +20 side yes, just like buying them. Direction therefore comes
from the order: a bid (buy YES) adds shares, an ask (sell YES, which the exchange may record as
"buy NO") removes them. Price is on the fill side's own scale: YES price = p if YES else 1 - p.
Cash in YES terms changes by -delta x yes_price.

Platform cash differs for short positions: holding q NO costs (1 - p) each, not -p:
    platform_cash = yes_cash + min(0, position)     (per leg)
"""
from __future__ import annotations

import bisect
import time
from dataclasses import dataclass, field
from datetime import datetime


def iso_to_ts(value: str | None) -> float:
    if not value:
        return 0.0
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


@dataclass
class Books:
    pos: dict[str, int] = field(default_factory=dict)
    yes_cash: dict[str, float] = field(default_factory=dict)
    fills: dict[str, int] = field(default_factory=dict)
    fill_ids: set = field(default_factory=set)
    realized: dict[str, float] = field(default_factory=dict)    # closed round trips, FIFO
    lots: dict[str, list] = field(default_factory=dict)         # open lots: [signed qty, YES price, ts]
    closed: list = field(default_factory=list)                  # matched round trips

    def add(self, ex: str, delta: float, yes_price: float, ts: float = 0.0) -> None:
        """Book a fill and realize P&L FIFO against opposite open lots (YES-equivalent terms)."""
        self.pos[ex] = self.pos.get(ex, 0) + int(round(delta))
        self.yes_cash[ex] = self.yes_cash.get(ex, 0.0) - delta * yes_price
        lots = self.lots.setdefault(ex, [])
        remaining = delta
        while remaining and lots and (lots[0][0] > 0) != (remaining > 0):
            lot = lots[0]
            closed = min(abs(lot[0]), abs(remaining))
            # long lot closed by a sale, or short lot closed by a buy: gain = sell price - buy price
            gain = closed * (yes_price - lot[1]) if lot[0] > 0 else closed * (lot[1] - yes_price)
            self.realized[ex] = self.realized.get(ex, 0.0) + gain
            self.closed.append({"exchange_id": ex, "qty": closed, "direction": "long" if lot[0] > 0 else "short",
                                "open_price": lot[1], "close_price": yes_price,
                                "opened_at": lot[2] if len(lot) > 2 else 0.0, "closed_at": ts, "gain": gain})
            lot[0] += closed if lot[0] < 0 else -closed
            remaining += closed if remaining < 0 else -closed
            if abs(lot[0]) < 1e-9:
                lots.pop(0)
        if abs(remaining) > 1e-9:
            lots.append([remaining, yes_price, ts])

    def total_realized(self) -> float:
        return sum(self.realized.values())

    def unrealized(self, mids: dict) -> float:
        """Open lots valued at mid: (mid - entry) per long share, (entry - mid) per short share."""
        total = 0.0
        for ex, lots in self.lots.items():
            mid = mids.get(ex)
            if mid is None:
                continue
            total += sum(lot[0] * (mid - lot[1]) for lot in lots)
        return total

    def platform_cash(self) -> float:
        return sum(self.yes_cash.get(ex, 0.0) + min(0, self.pos.get(ex, 0))
                   for ex in set(self.pos) | set(self.yes_cash))

    def total_yes_cash(self) -> float:
        return sum(self.yes_cash.values())


def is_ours(fill: dict, order_ids: set[str], legacy_exchanges: set[str],
            epoch_ts: float, legacy_until_ts: float, foreign: set[str] | frozenset = frozenset(),
            anchors: dict[str, list[float]] | None = None, orphan_window_s: float = 600.0) -> bool:
    oid = str(fill.get("orderId"))
    if oid in foreign:
        return False
    if oid in order_ids:
        return True
    ts = iso_to_ts(fill.get("filledAt"))
    if ts < epoch_ts:
        return False
    ex = str(fill.get("exchangeId"))
    if ts < legacy_until_ts and ex in legacy_exchanges:
        return True
    times = (anchors or {}).get(ex)
    if times:                         # orphan: we placed a live order on this leg shortly before
        i = bisect.bisect_right(times, ts + 60.0)
        return i > 0 and ts - times[i - 1] <= orphan_window_s
    return False


def kind_from_order(action: str, side: str) -> str:
    """Economic direction of an order in YES terms: 'bid' adds YES exposure, 'ask' removes it."""
    action, side = action.lower(), side.lower()
    adds = (action == "buy") == (side == "yes")     # buy YES or sell NO -> bid; sell YES or buy NO -> ask
    return "bid" if adds else "ask"


def rebuild(fills: list[dict], order_ids: set[str], legacy_exchanges: set[str],
            epoch_ts: float, legacy_until_ts: float, kinds: dict[str, str],
            foreign: set[str] | frozenset = frozenset(), anchors: dict[str, list[float]] | None = None,
            orphan_window_s: float = 600.0) -> tuple[Books, set[str]]:
    """Returns (books, order ids of our fills whose direction is unknown: look them up, rebuild)."""
    books, unknown = Books(), set()
    for fill in sorted(fills, key=lambda f: (iso_to_ts(f.get("filledAt")), str(f.get("id")))):   # oldest first (FIFO)
        fid = fill.get("id")
        if fid in books.fill_ids or not is_ours(fill, order_ids, legacy_exchanges, epoch_ts, legacy_until_ts,
                                                foreign, anchors, orphan_window_s):
            continue
        oid = str(fill.get("orderId"))
        kind = kinds.get(oid)
        if kind is None:
            unknown.add(oid)
            continue
        qty = abs(float(fill.get("quantity") or 0))
        price = fill.get("price")
        if not qty or price is None:
            continue
        books.fill_ids.add(fid)
        side = str(fill.get("side") or ("yes" if float(fill.get("quantity") or 0) > 0 else "no")).lower()
        yes_price = float(price) if side == "yes" else 1.0 - float(price)
        delta = qty if kind == "bid" else -qty
        ex = str(fill.get("exchangeId"))
        books.add(ex, delta, yes_price, iso_to_ts(fill.get("filledAt")))
        books.fills[ex] = books.fills.get(ex, 0) + 1
    return books, unknown


def sync_fills(client, slug: str, ledger, exchanges: set[str], epoch_ts: float,
               page: int = 200, overlap_s: float = 900.0) -> int:
    """Bring the local fill cache up to date; returns how many new fills were stored.

    1. backfill: every leg in `exchanges` not yet backfilled is paged on its own (newest first,
       down to epoch_ts), so other strategies' history elsewhere is never read
    2. incremental: newest tournament-wide fills, down to the last sync time minus an overlap
    """
    added = 0
    started = time.time()
    done = ledger.backfilled_exchanges()
    for ex in sorted(exchanges - done):
        cursor = None
        while True:
            params = {"limit": page, "exchangeId": ex}
            if cursor:
                params["cursor"] = cursor
            payload = client.get(f"/tournaments/{slug}/portfolio/fills", params)
            rows = [f for f in payload.get("data") or [] if iso_to_ts(f.get("filledAt")) >= epoch_ts]
            added += ledger.cache_fills(rows)
            pagination = payload.get("pagination") or {}
            cursor = pagination.get("nextCursor")
            if len(rows) < len(payload.get("data") or []) or not pagination.get("hasMore") or not cursor:
                break
        ledger.mark_backfilled(ex, started)
    watermark = ledger.fills_synced_at()
    if watermark is None:                 # first run: the backfill covered history
        ledger.set_fills_synced_at(started)
        return added
    cursor, stop = None, watermark - overlap_s
    while True:
        params = {"limit": page}
        if cursor:
            params["cursor"] = cursor
        payload = client.get(f"/tournaments/{slug}/portfolio/fills", params)
        data = payload.get("data") or []
        rows = [f for f in data if iso_to_ts(f.get("filledAt")) >= max(stop, epoch_ts)]
        added += ledger.cache_fills(rows)
        pagination = payload.get("pagination") or {}
        cursor = pagination.get("nextCursor")
        if len(rows) < len(data) or not pagination.get("hasMore") or not cursor:
            break
    ledger.set_fills_synced_at(started)
    return added
