"""Order manager: the only component that places or cancels orders.

Quotes are managed PER LEG. The exchange places batch orders one at a time (~3-7 s each), so
tearing everything down on every update left quotes up for only seconds. Now:
  - only legs whose quotes changed are touched: cancel-all {exchangeId} (1 write per leg),
    then one batch with just those legs' new quotes (1 write)
  - a safe quote stays up at least min_rest_s, and is only replaced if its price is off by
    >= requote_ticks or its size by > 25%, or it is about to expire
  - unsafe quotes (wrong side of fair value) and sides that must come down are replaced at once
  - expiry is counted from when the batch is sent (generous, since placement is slow)
Live mode requires the arb engine to be stopped: emergency stops use a tournament-wide cancel.

Shadow mode never calls the API: quotes are "resting" in memory and fills are simulated
from the market's trade tape (a trade at or through our price fills us first, since our
quote improves the best price).
"""
from __future__ import annotations

import logging
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from arb.client import ApiError

log = logging.getLogger(__name__)


def _iso_ts(value) -> float:
    if not value:
        return 0.0
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


@dataclass(frozen=True)
class QuoteSpec:
    exchange_id: str
    kind: str          # "bid" (buy YES) | "ask" (sell YES)
    price: float
    qty: int


@dataclass
class Resting:
    order_id: str
    spec: QuoteSpec
    placed_at: float          # when the exchange confirmed it (it is "up" from here)
    remaining: int
    expires_at: float = float("inf")


@dataclass
class OrderManager:
    client: Any
    tournament_id: str
    cfg: Any
    live: bool
    resting: dict[str, Resting] = field(default_factory=dict)
    known: dict[str, QuoteSpec] = field(default_factory=dict)    # every order id we ever placed
    last_refresh: float = 0.0
    refreshes: int = 0
    writes: list[float] = field(default_factory=list)
    errors: int = 0
    last_error: str = ""
    # True when an order call failed or timed out: orders may exist that we don't know about.
    # The engine then forces a tournament-wide cancel-all and an early position reconcile.
    unknown_state: bool = False
    in_flight: bool = False          # a batch is being placed (the exchange places it slowly)
    # Batches whose call failed: the exchange may still have placed some of their orders.
    failed_batches: list = field(default_factory=list)   # [(sent_ts, [QuoteSpec, ...])]

    # --- views ------------------------------------------------------------------------

    def own_levels(self, exchange_id: str) -> tuple[dict[float, float], dict[float, float]]:
        bids: dict[float, float] = {}
        asks: dict[float, float] = {}
        for r in self.resting.values():
            if r.spec.exchange_id != exchange_id:
                continue
            side = bids if r.spec.kind == "bid" else asks
            side[round(r.spec.price, 3)] = side.get(round(r.spec.price, 3), 0.0) + r.remaining
        return bids, asks

    def quotes_for(self, exchange_id: str) -> dict[str, Resting]:
        return {r.spec.kind: r for r in self.resting.values() if r.spec.exchange_id == exchange_id}

    def writes_last_minute(self, now: float) -> int:
        self.writes = [t for t in self.writes if now - t < 60]
        return len(self.writes)

    def oldest_age(self, now: float) -> float:
        return max((now - r.placed_at for r in self.resting.values()), default=0.0)

    def _by_leg(self, items, key=lambda x: x) -> dict[str, dict[str, object]]:
        out: dict[str, dict[str, object]] = {}
        for item in items:
            spec = key(item)
            out.setdefault(spec.exchange_id, {})[spec.kind] = item
        return out

    def plan_changes(self, desired: list[QuoteSpec], now: float,
                     unsafe: set[str] | None = None) -> tuple[set[str], list[QuoteSpec], bool]:
        """Which legs to replace. Returns (legs, new quotes for those legs, urgent?).

        urgent = a quote is unsafe or a side must come down: do it now, ignoring timers.
        """
        unsafe = unsafe or set()
        wanted = self._by_leg(desired)
        current = self._by_leg(self.resting.values(), key=lambda r: r.spec)
        change, urgent = set(), False
        for ex in set(wanted) | set(current):
            w, c = wanted.get(ex, {}), current.get(ex, {})
            if not w and not c:
                continue
            if (ex in unsafe and c) or set(c) - set(w):          # unsafe, or a side must come down
                change.add(ex)
                urgent = True
                continue
            if not c:                                             # nothing up yet: place now
                change.add(ex)
                continue
            if any(r.expires_at - now <= self.cfg.requote_before_expiry_s for r in c.values()):
                change.add(ex)
                continue
            if min(now - r.placed_at for r in c.values()) < self.cfg.min_rest_s:
                continue                                          # let it rest
            if set(w) - set(c):                                   # add a missing side
                change.add(ex)
                continue
            for kind, spec in w.items():
                r = c[kind]
                ticks_off = abs(self.cfg.ticks(r.spec.price) - self.cfg.ticks(spec.price))
                size_off = abs(r.remaining - spec.qty) / max(r.spec.qty, 1)
                if ticks_off >= self.cfg.requote_ticks or size_off > self.cfg.size_change_to_requote:
                    change.add(ex)
                    break
        place = [spec for ex in sorted(change) for spec in wanted.get(ex, {}).values()]
        return change, place, urgent

    def needs_refresh(self, desired: list[QuoteSpec], now: float) -> bool:
        legs, _, _ = self.plan_changes(desired, now)
        return bool(legs)

    # --- actions ------------------------------------------------------------------------

    def _write(self, path: str, body: dict):
        self.writes.append(time.time())
        return self.client.post(path, body)

    def apply(self, legs: set[str], place: list[QuoteSpec], now: float) -> list[str]:
        """Cancel quotes on `legs`, then place `place` (only quotes for those legs). Blocking."""
        self.refreshes += 1
        failed: set[str] = set()
        for ex in sorted(legs):
            ids = [oid for oid, r in self.resting.items() if r.spec.exchange_id == ex]
            if not ids:
                continue
            if self.live:
                try:
                    self._write("/orders/cancel-all", {"exchangeId": ex, "tournamentId": self.tournament_id})
                except ApiError as exc:
                    self.errors += 1
                    self.unknown_state = True
                    self.last_error = f"cancel {ex}: {exc}"
                    log.error("cancel on %s failed (state unknown): %s", ex, exc)
                    failed.add(ex)
                    continue
            for oid in ids:
                self.resting.pop(oid, None)
        place = [p for p in place if p.exchange_id not in failed]
        placed = self._place(place) if place else []
        self.last_refresh = time.time()          # timers count from when the update FINISHED
        return placed

    def _place(self, specs: list[QuoteSpec]) -> list[str]:
        sent = time.time()
        expires_at = sent + self.cfg.quote_expiry_s
        if not self.live:
            ids = []
            for spec in specs:
                oid = f"shadow-{uuid.uuid4().hex[:10]}"
                self.resting[oid] = Resting(oid, spec, time.time(), spec.qty, expires_at)
                self.known[oid] = spec
                ids.append(oid)
            return ids
        expiry = datetime.fromtimestamp(expires_at, tz=timezone.utc)
        expiry_iso = expiry.strftime("%Y-%m-%dT%H:%M:%S.") + f"{expiry.microsecond // 1000:03d}Z"
        body = {
            "idempotencyKey": f"mm-{uuid.uuid4()}",
            "orders": [{
                "exchangeId": d.exchange_id, "side": "yes",
                "action": "buy" if d.kind == "bid" else "sell",
                "quantity": d.qty, "price": d.price, "expirationDate": expiry_iso,
                "tournamentId": self.tournament_id,
            } for d in specs],
        }
        self.in_flight = True
        try:
            response = self._write("/orders/batch", body)
        except ApiError as exc:
            self.errors += 1
            self.unknown_state = True        # the batch may have landed partly or fully
            self.failed_batches.append((sent, list(specs)))
            self.last_error = f"batch: {exc}"
            log.error("batch placement failed (state unknown, will cancel-all): %s", exc)
            return []
        finally:
            self.in_flight = False
        confirmed = time.time()
        placed = []
        for item in response.get("results") or []:
            index = item.get("index")
            if index is None or index >= len(specs):
                continue
            spec, data = specs[index], item.get("data") or {}
            oid = data.get("orderId")
            if not item.get("ok") or oid is None:
                self.errors += 1
                self.last_error = f"quote rejected: {data}"
                log.warning("quote %s rejected: %s", spec, data)
                continue
            oid = str(oid)
            self.known[oid] = spec
            traded = int(round(abs(float(data.get("quantityTraded") or 0))))
            if data.get("open", True):
                self.resting[oid] = Resting(oid, spec, confirmed, max(0, spec.qty - traded), expires_at)
            placed.append(oid)
        return placed

    def refresh(self, desired: list[QuoteSpec], now: float) -> list[str]:
        """Replace everything (used for tests and full resets): every leg involved is redone."""
        legs = {d.exchange_id for d in desired} | {r.spec.exchange_id for r in self.resting.values()}
        return self.apply(legs, desired, now)

    def pull(self, exchange_id: str) -> None:
        """Cancel every quote on one leg (1 write)."""
        ids = [oid for oid, r in self.resting.items() if r.spec.exchange_id == exchange_id]
        if not ids:
            return
        if self.live:
            try:
                self._write("/orders/cancel-all", {"exchangeId": exchange_id, "tournamentId": self.tournament_id})
            except ApiError as exc:
                self.errors += 1
                self.last_error = f"pull {exchange_id}: {exc}"
                return
        for oid in ids:
            self.resting.pop(oid, None)

    def cancel_everything(self, force: bool = False) -> bool:
        """Tournament-wide cancel. `force` sends it even when we think nothing is resting."""
        if self.live and (self.resting or force or self.unknown_state):
            try:
                self._write("/orders/cancel-all", {"tournamentId": self.tournament_id})
            except ApiError as exc:
                self.errors += 1
                self.last_error = f"cancel everything: {exc}"
                return False
        self.resting = {}
        self.unknown_state = False
        return True

    def shutdown_sweep(self, sleep=time.sleep, rounds: int = 3) -> int:
        """Stop for real: a batch still being placed can create quotes AFTER a cancel-all, so
        cancel, wait for any in-flight batch, cancel again, and confirm nothing is left open.
        Returns the number of open orders left (0 = clean)."""
        if not self.live:
            self.resting = {}
            return 0
        left = -1
        for attempt in range(rounds):
            self.cancel_everything(force=True)
            waited = 0.0
            while self.in_flight and waited < 60:
                sleep(1.0)
                waited += 1.0
            self.cancel_everything(force=True)
            try:
                open_orders = self.client.get(
                    "/orders", {"status": "open", "tournamentId": self.tournament_id, "limit": 200}).get("data") or []
                left = len(open_orders)
            except ApiError as exc:
                self.last_error = f"shutdown check: {exc}"
                left = -1
            if left == 0:
                # An abandoned batch can still create orders after this check: confirm again later.
                sleep(15.0)
                try:
                    again = self.client.get("/orders", {"status": "open", "tournamentId": self.tournament_id,
                                                        "limit": 200}).get("data") or []
                except ApiError:
                    again = []
                if not again:
                    return 0
                left = len(again)
            sleep(10.0)
        return left

    def claim_failed_batches(self, now: float, window_s: float = 180.0) -> list[tuple[str, QuoteSpec]]:
        """Find orders that failed batches actually placed, so their fills are recognised as ours.

        Matches recent orders by leg, size and price: a bid is "buy yes @ p"; an ask is
        "sell yes @ p" or, as the exchange may record it, "buy no @ 1 - p". Blocking.
        """
        if not self.live or not self.failed_batches:
            self.failed_batches = []
            return []
        recent: list[dict] = []
        for status in ("closed", "open"):
            try:
                recent += self.client.get("/orders", {"status": status, "tournamentId": self.tournament_id,
                                                      "limit": 100}).get("data") or []
            except ApiError as exc:
                self.last_error = f"claim lookup: {exc}"
                return []
        claimed: list[tuple[str, QuoteSpec]] = []
        for sent, specs in self.failed_batches:
            for order in recent:
                oid = str(order.get("id"))
                if oid in self.known:
                    continue
                created = _iso_ts(order.get("createdAt"))
                if created < sent - 5 or created > sent + window_s:
                    continue
                for spec in specs:
                    if str(order.get("exchangeId")) != spec.exchange_id or int(order.get("quantity") or 0) != spec.qty:
                        continue
                    action, side = str(order.get("action")), str(order.get("side"))
                    price = float(order.get("priceLimit") or -1)
                    bid_match = spec.kind == "bid" and action == "buy" and side == "yes" and abs(price - spec.price) < 1e-6
                    ask_match = spec.kind == "ask" and (
                        (action == "sell" and side == "yes" and abs(price - spec.price) < 1e-6)
                        or (action == "buy" and side == "no" and abs(price - (1 - spec.price)) < 1e-6))
                    if bid_match or ask_match:
                        self.known[oid] = spec
                        claimed.append((oid, spec))
                        break
        self.failed_batches = [b for b in self.failed_batches if now - b[0] < window_s]
        return claimed

    def drop_exchange(self, exchange_id: str) -> None:
        """Forget quotes on one leg after an out-of-band cancel (guardian pull)."""
        for oid in [o for o, r in self.resting.items() if r.spec.exchange_id == exchange_id]:
            self.resting.pop(oid, None)

    # --- fills ----------------------------------------------------------------------------

    def on_fill(self, order_id: str, qty: int) -> QuoteSpec | None:
        spec = self.known.get(str(order_id))
        resting = self.resting.get(str(order_id))
        if resting:
            resting.remaining -= qty
            if resting.remaining <= 0:
                self.resting.pop(str(order_id), None)
        return spec

    def simulate_trade(self, exchange_id: str, price: float, qty: float) -> list[tuple[str, QuoteSpec, int]]:
        """Shadow mode: a trade at/through our quote fills it (we were the best price)."""
        fills = []
        for oid, r in list(self.resting.items()):
            if r.spec.exchange_id != exchange_id or qty <= 0:
                continue
            hit = (r.spec.kind == "bid" and price <= r.spec.price + 1e-9) or \
                  (r.spec.kind == "ask" and price >= r.spec.price - 1e-9)
            if hit:
                filled = int(min(r.remaining, qty))
                if filled > 0:
                    qty -= filled
                    fills.append((oid, r.spec, filled))
        return fills

    def expire(self, now: float) -> None:
        """Drop quotes past their expiry (the exchange removes them; no event announces it)."""
        for oid, r in list(self.resting.items()):
            if now >= r.expires_at:
                self.resting.pop(oid, None)
