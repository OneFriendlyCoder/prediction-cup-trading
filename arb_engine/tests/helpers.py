from __future__ import annotations

from typing import Any

from arb.config import Config
from arb.models import ArbGroup, ExchangeBook, GroupBook, Leg, Level


def make_book(group_id: str, legs: dict[str, tuple[list, list]]) -> GroupBook:
    """legs: exchange_id -> (bids [(price, qty)], asks [(price, qty)])."""
    exchanges = {}
    for exchange_id, (bids, asks) in legs.items():
        exchanges[exchange_id] = ExchangeBook(
            exchange_id=exchange_id,
            option="YES",
            bids=sorted((Level(p, q) for p, q in bids), key=lambda l: -l.price),
            asks=sorted((Level(p, q) for p, q in asks), key=lambda l: l.price),
            as_of_sequence=1,
        )
    return GroupBook(group_id, exchanges, fetched_at=0.0)


def make_group(group_id: str, exchange_ids, allow_yes=False, allow_no=True) -> ArbGroup:
    return ArbGroup(
        group_id=group_id,
        label=f"Race {group_id}",
        legs=tuple(Leg(f"m{e}", e, f"Party {e}", f"Will Party {e} win?") for e in exchange_ids),
        allow_all_yes=allow_yes,
        allow_all_no=allow_no,
        settlement_date=None,
    )


def make_config(**overrides) -> Config:
    base: dict[str, Any] = dict(api_key="test-key", depth_fraction=1.0, cooldown_seconds=30.0,
                                unwind_enabled=False)
    base.update(overrides)
    return Config(**base)


class FakeClient:
    """Routes (METHOD, path) -> response dict or callable(payload) -> response."""

    def __init__(self, routes: dict):
        self.routes = routes
        self.calls: list[tuple[str, str, Any]] = []

    def _handle(self, method: str, path: str, payload):
        self.calls.append((method, path, payload))
        handler = self.routes.get((method, path))
        if handler is None:
            raise AssertionError(f"unexpected call {method} {path}")
        return handler(payload) if callable(handler) else handler

    def get(self, path, params=None):
        return self._handle("GET", path, params)

    def post(self, path, body=None):
        return self._handle("POST", path, body)

    def delete(self, path, body=None):
        return self._handle("DELETE", path, body)

    def calls_to(self, method: str, path: str) -> list[Any]:
        return [payload for m, p, payload in self.calls if m == method and p == path]
