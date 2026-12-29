"""Order books kept current from realtime pushes, with the API's revision and version rules.

Rules (from the API docs, Realtime section):
  - Each topic's batch carries delivery.revision / previousRevision.
      * check resyncRequired FIRST: refetch from REST, advance the revision
      * revision <= last accepted          -> duplicate: ignore its trades
      * previousRevision > last accepted   -> a batch was missed: refetch from REST
  - Pushed books carry asOf {sequence, at}; keep a pushed book only if it is newer
    (compare sequence, then at). Books apply even when their batch is a duplicate.
  - A trade with sequence null also requires a refetch.
  - Refetch on initial subscription, reconnect and token refresh too.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone

_FRACTION = re.compile(r"(\.\d{1,6})\d*")


def parse_at(value: str | None) -> datetime | None:
    """ISO time with up to 7 fractional digits (the engine emits 7) -> aware datetime."""
    if not value:
        return None
    text = _FRACTION.sub(lambda m: m.group(1), value.replace("Z", "+00:00"), count=1)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def is_newer(new_seq: int | None, new_at: str | None, old_seq: int | None, old_at: str | None) -> bool:
    """Book version order: sequence first, then the engine clock. A held null version loses."""
    if old_seq is None and old_at is None:
        return True
    if new_seq is None:
        return False
    if old_seq is None or new_seq != old_seq:
        return old_seq is None or new_seq > old_seq
    new_t, old_t = parse_at(new_at), parse_at(old_at)
    return bool(new_t and (old_t is None or new_t > old_t))


def _levels(raw, descending: bool) -> list[tuple[float, float]]:
    levels = [(float(l["price"]), float(l["quantity"])) for l in raw or []
              if l.get("price") is not None and float(l.get("quantity") or 0) > 0]
    levels.sort(key=lambda lv: lv[0], reverse=descending)
    return levels


@dataclass
class Book:
    exchange_id: str
    market_id: str
    bids: list[tuple[float, float]] = field(default_factory=list)   # best first
    asks: list[tuple[float, float]] = field(default_factory=list)   # best first
    seq: int | None = None
    at: str | None = None
    next_expiry: str | None = None
    updated: float = 0.0          # local receive time
    source: str = ""

    def tob(self) -> tuple:
        bid = self.bids[0] if self.bids else (None, None)
        ask = self.asks[0] if self.asks else (None, None)
        return (bid[0], bid[1], ask[0], ask[1])


def classify_batch(last_revision: int | None, delivery: dict, resync_required: bool) -> tuple[str, int | None]:
    """Returns (verdict, new last revision). verdict: resync | duplicate | gap | ok."""
    revision = delivery.get("revision")
    previous = delivery.get("previousRevision")
    if resync_required:
        if revision is not None and (last_revision is None or revision > last_revision):
            last_revision = revision
        return "resync", last_revision
    if revision is None:
        return "resync", last_revision
    if last_revision is not None and revision <= last_revision:
        return "duplicate", last_revision
    missed = last_revision is not None and previous is not None and previous > last_revision
    return ("gap" if missed else "ok"), revision


class BookStore:
    def __init__(self):
        self.books: dict[str, Book] = {}
        self.revisions: dict[str, int | None] = {}     # topic -> last accepted revision

    def _apply(self, exchange_id: str, market_id: str, payload: dict, now: float, source: str) -> Book | None:
        as_of = payload.get("asOf") or {}
        seq, at = as_of.get("sequence"), as_of.get("at")
        held = self.books.get(exchange_id)
        if held is not None and not is_newer(seq, at, held.seq, held.at):
            return None
        book = Book(
            exchange_id=exchange_id,
            market_id=market_id,
            bids=_levels(payload.get("bids"), descending=True),
            asks=_levels(payload.get("asks"), descending=False),
            seq=seq, at=at, next_expiry=payload.get("nextExpiryAt"),
            updated=now, source=source,
        )
        self.books[exchange_id] = book
        return book

    def apply_push(self, payload: dict, market_id: str, now: float) -> Book | None:
        return self._apply(str(payload.get("exchangeId")), market_id, payload, now, "ws")

    def apply_rest(self, exchange_id: str, market_id: str, payload: dict, now: float) -> Book | None:
        return self._apply(exchange_id, market_id, payload, now, "rest")
