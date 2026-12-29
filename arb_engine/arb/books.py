"""Quotes and order books (YES-normalized) from the REST API.

Two-stage scan, to stay inside the read budget:
  1. fetch_quotes: best bid/ask for every leg via GET /exchanges/prices (100 ids per call).
  2. fetch_group_book: full depth via GET /exchanges/{id}/orderbook, only for groups whose
     top-of-book already shows an edge.
"""
from __future__ import annotations

import time
from typing import Any, Iterable

from .models import ArbGroup, ExchangeBook, GroupBook, Level, Quote


def _levels(raw: list[dict] | None, best_first_desc: bool) -> list[Level]:
    levels = []
    for item in raw or []:
        price, qty = item.get("price"), item.get("quantity")
        if price is None or qty is None:
            continue
        price, qty = float(price), float(qty)
        if qty > 0:
            levels.append(Level(price, qty))
    levels.sort(key=lambda level: level.price, reverse=best_first_desc)
    return levels


def _num(value) -> float | None:
    return None if value is None else float(value)


def parse_exchange_book(payload: dict[str, Any], exchange_id: str) -> ExchangeBook:
    as_of = payload.get("asOf") or {}
    return ExchangeBook(
        exchange_id=str(payload.get("exchangeId") or exchange_id),
        option=payload.get("option"),
        bids=_levels(payload.get("bids"), best_first_desc=True),
        asks=_levels(payload.get("asks"), best_first_desc=False),
        as_of_sequence=as_of.get("sequence"),
        as_of_at=as_of.get("at"),
    )


def fetch_exchange_book(client, exchange_id: str, tournament_id: str | None, depth: int) -> ExchangeBook:
    payload = client.get(
        f"/exchanges/{exchange_id}/orderbook", {"tournamentId": tournament_id, "depth": depth}
    )
    return parse_exchange_book(payload, exchange_id)


def fetch_group_book(client, group: ArbGroup, tournament_id: str | None, depth: int) -> GroupBook:
    books = {
        exchange_id: fetch_exchange_book(client, exchange_id, tournament_id, depth)
        for exchange_id in group.exchange_ids
    }
    return GroupBook(group.group_id, books, time.time())


def fetch_quotes(client, exchange_ids: Iterable[str], tournament_id: str | None) -> dict[str, Quote]:
    ids = list(dict.fromkeys(exchange_ids))
    quotes: dict[str, Quote] = {}
    for start in range(0, len(ids), 100):
        chunk = ids[start:start + 100]
        payload = client.get(
            "/exchanges/prices", {"ids": ",".join(chunk), "tournamentId": tournament_id}
        )
        for item in payload.get("data") or []:
            exchange_id = str(item.get("exchangeId"))
            quotes[exchange_id] = Quote(exchange_id, _num(item.get("bestBid")), _num(item.get("bestAsk")))
    return quotes
