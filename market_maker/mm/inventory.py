"""Inventory and P&L in YES-equivalent terms.

Per leg (exchange) we keep:
  pos   signed YES shares: +q = long YES; -q = short YES, which on this platform is held as
        q NO shares (selling YES you don't own is converted to buying NO)
  cash  cash flow of the market maker's own fills: buy YES q @ p -> -p*q, sell YES q @ p -> +p*q

This accounting is exact for P&L: with the platform's NO share costing (1 - p), every outcome
pays the same. (The platform debits more cash for a NO buy than +p*q suggests: that is a
capital-usage question, handled by Config.max_capital, not a P&L one.)

Race risk: in a race with legs i, outcome "leg o wins" pays pos_o (YES pays 1, short owes 1),
and "nobody listed wins" pays 0. So the race P&L in outcome o is  C + pos_o, and
    worst-case P&L = C + min(0, min_i pos_i),   C = sum of the legs' cash flows.
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Inventory:
    pos: dict[str, int] = field(default_factory=dict)
    cash: dict[str, float] = field(default_factory=dict)
    spread_pnl: dict[str, float] = field(default_factory=dict)   # vs fair value at fill time
    fills: dict[str, int] = field(default_factory=dict)
    lots: dict[str, list] = field(default_factory=dict)          # open FIFO lots: [signed qty, price, ts]

    def _lot_fill(self, exchange_id: str, delta: float, price: float, ts: float) -> None:
        lots = self.lots.setdefault(exchange_id, [])
        remaining = delta
        while remaining and lots and (lots[0][0] > 0) != (remaining > 0):
            closed = min(abs(lots[0][0]), abs(remaining))
            lots[0][0] += closed if lots[0][0] < 0 else -closed
            remaining += closed if remaining < 0 else -closed
            if abs(lots[0][0]) < 1e-9:
                lots.pop(0)
        if abs(remaining) > 1e-9:
            lots.append([remaining, price, ts])

    def entry(self, exchange_id: str) -> float | None:
        """Average entry price of the open position (YES terms), or None if flat."""
        lots = self.lots.get(exchange_id) or []
        qty = sum(abs(l[0]) for l in lots)
        return sum(abs(l[0]) * l[1] for l in lots) / qty if qty else None

    def age(self, exchange_id: str, now: float) -> float:
        """Seconds since the oldest open lot was opened (0 if flat)."""
        lots = self.lots.get(exchange_id) or []
        return now - min(l[2] for l in lots) if lots and any(l[2] for l in lots) else 0.0

    def apply_fill(self, exchange_id: str, kind: str, price: float, qty: int, fair: float | None,
                   ts: float = 0.0) -> None:
        sign = 1 if kind == "bid" else -1
        self.pos[exchange_id] = self.pos.get(exchange_id, 0) + sign * qty
        self.cash[exchange_id] = self.cash.get(exchange_id, 0.0) - sign * price * qty
        self._lot_fill(exchange_id, sign * qty, price, ts)
        if fair is not None:
            edge = (fair - price) if kind == "bid" else (price - fair)
            self.spread_pnl[exchange_id] = self.spread_pnl.get(exchange_id, 0.0) + edge * qty
        self.fills[exchange_id] = self.fills.get(exchange_id, 0) + 1

    def set_position(self, exchange_id: str, pos: int) -> None:
        self.pos[exchange_id] = pos

    def leg_pnl(self, exchange_id: str, mid: float | None) -> float:
        pos = self.pos.get(exchange_id, 0)
        value = pos * mid if mid is not None else 0.0
        return self.cash.get(exchange_id, 0.0) + value

    def total_pnl(self, mids: dict[str, float | None]) -> float:
        legs = set(self.pos) | set(self.cash)
        return sum(self.leg_pnl(ex, mids.get(ex)) for ex in legs)

    def total_spread_pnl(self) -> float:
        return sum(self.spread_pnl.values())

    def race_worst(self, legs: list[str], extra: dict[str, tuple[int, float]] | None = None) -> float:
        """Worst-outcome P&L for a race; `extra` adds hypothetical (dpos, dcash) per leg."""
        extra = extra or {}
        cash = sum(self.cash.get(ex, 0.0) + extra.get(ex, (0, 0.0))[1] for ex in legs)
        positions = [self.pos.get(ex, 0) + extra.get(ex, (0, 0.0))[0] for ex in legs]
        return cash + min(0, min(positions) if positions else 0)

    def max_size_within(self, legs: list[str], exchange_id: str, kind: str, price: float,
                        size: int, max_loss: float) -> int:
        """Largest size <= `size` whose full fill keeps the race's worst case >= -max_loss."""
        sign = 1 if kind == "bid" else -1
        while size > 0:
            worst = self.race_worst(legs, {exchange_id: (sign * size, -sign * price * size)})
            if worst >= -max_loss:
                return size
            size -= 1
        return 0


@dataclass
class Markouts:
    """Price change after each fill: did the market move against us right after we traded?"""
    horizons: tuple[float, ...]
    pending: list[dict] = field(default_factory=list)
    done: list[dict] = field(default_factory=list)

    def add(self, ts: float, exchange_id: str, kind: str, price: float, qty: int) -> dict:
        fill = {"ts": ts, "exchange_id": exchange_id, "kind": kind, "price": price, "qty": qty,
                **{f"m{int(h)}": None for h in self.horizons}}
        self.pending.append(fill)
        return fill

    def update(self, now: float, mid_of) -> list[dict]:
        """Fill in horizons that have elapsed; returns fills that completed every horizon."""
        finished = []
        for fill in self.pending:
            for h in self.horizons:
                key = f"m{int(h)}"
                if fill[key] is None and now - fill["ts"] >= h:
                    mid = mid_of(fill["exchange_id"])
                    if mid is not None:
                        move = mid - fill["price"]
                        fill[key] = round(move if fill["kind"] == "bid" else -move, 5)
            if all(fill[f"m{int(h)}"] is not None for h in self.horizons):
                finished.append(fill)
        for fill in finished:
            self.pending.remove(fill)
            self.done.append(fill)
        return finished

    def leg_stats(self, exchange_id: str, now: float, window_s: float) -> dict:
        last_h = f"m{int(self.horizons[-1])}"
        rows = [f for f in self.done if f["exchange_id"] == exchange_id]
        recent_losers = sum(1 for f in rows if f["ts"] >= now - window_s and (f[last_h] or 0) < 0)
        values = [f[last_h] for f in rows if f[last_h] is not None]
        first_h = f"m{int(self.horizons[0])}"
        firsts = [f[first_h] for f in rows if f[first_h] is not None]
        return {
            "count": len(rows),
            "recent_losers": recent_losers,
            f"avg_{last_h}": (sum(values) / len(values)) if values else None,
            f"avg_{first_h}": (sum(firsts) / len(firsts)) if firsts else None,
        }
