"""Core data types. All book prices are YES-normalized, as the API serves them."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

TICK = 0.005
MIN_PRICE = 0.005
MAX_PRICE = 0.995
EPS = 1e-9

ALL_YES = "all_yes"   # buy YES in every market of the group; pays 1 per set (needs exhaustive)
ALL_NO = "all_no"     # buy NO in every market of the group; pays >= N-1 per set (needs exclusive)


def to_tick(price: float) -> float:
    """Snap to the 0.005 grid and clamp to the tradable range."""
    snapped = round(round(price / TICK) * TICK, 3)
    return min(MAX_PRICE, max(MIN_PRICE, snapped))


def payout_per_set(kind: str, n_legs: int) -> float:
    """Guaranteed payout of one complete set.

    all_no: at most one leg can resolve YES, so at least N-1 NO shares pay. If no listed
    party wins (e.g. an independent, or a 50-50 Senate), all N pay; we count only N-1.
    """
    return 1.0 if kind == ALL_YES else float(n_legs - 1)


def side_for(kind: str) -> str:
    return "yes" if kind == ALL_YES else "no"


@dataclass(frozen=True)
class Level:
    price: float
    qty: float


@dataclass(frozen=True)
class Quote:
    exchange_id: str
    bid: float | None   # best YES bid
    ask: float | None   # best YES ask


@dataclass
class ExchangeBook:
    exchange_id: str
    option: str | None
    bids: list[Level]   # YES bids, best (highest) first
    asks: list[Level]   # YES asks, best (lowest) first
    as_of_sequence: int | None = None
    as_of_at: str | None = None


@dataclass
class GroupBook:
    """Order books of every leg in one arb group, keyed by exchange id."""
    group_id: str
    exchanges: dict[str, ExchangeBook]
    fetched_at: float

    def version(self) -> dict[str, int | None]:
        return {eid: book.as_of_sequence for eid, book in self.exchanges.items()}


@dataclass(frozen=True)
class Leg:
    market_id: str
    exchange_id: str
    party: str
    title: str


@dataclass(frozen=True)
class ArbGroup:
    """Separate binary markets on the same race, one per party: at most one can resolve YES."""
    group_id: str              # "race:<raceId>:<stageId>" or "title:<race name>"
    label: str                 # e.g. "U.S. Senate Rhode Island"
    legs: tuple[Leg, ...]
    allow_all_yes: bool
    allow_all_no: bool
    settlement_date: datetime | None
    notes: str = ""

    @property
    def exchange_ids(self) -> tuple[str, ...]:
        return tuple(leg.exchange_id for leg in self.legs)

    def allowed_kinds(self) -> list[str]:
        kinds = []
        if self.allow_all_yes:
            kinds.append(ALL_YES)
        if self.allow_all_no:
            kinds.append(ALL_NO)
        return kinds


@dataclass(frozen=True)
class LegPlan:
    exchange_id: str
    side: str            # "yes" | "no"
    action: str          # "buy" | "sell"
    price: float         # side-relative limit price, on tick
    qty: int
    expected_value: float  # cash paid (buy) or received (sell) at the walked book prices


@dataclass(frozen=True)
class Opportunity:
    group_id: str
    kind: str
    qty: int
    legs: tuple[LegPlan, ...]
    total_cost: float
    payout: float
    profit: float
    marginal_edge: float   # edge per set on the last (worst-priced) set taken
    book_version: dict

    @property
    def edge_per_set(self) -> float:
        return self.profit / self.qty if self.qty else 0.0
