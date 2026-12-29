"""SQLite ledger: our orders (live or shadow), every signal we evaluated, and events."""
from __future__ import annotations

import sqlite3
import time
from collections import defaultdict
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    order_id TEXT PRIMARY KEY, ts REAL, mode TEXT, exchange_id TEXT, race TEXT, party TEXT,
    side TEXT, action TEXT, qty INTEGER, limit_price REAL, fair REAL, edge REAL,
    status TEXT, filled INTEGER, avg_price REAL, closed_ts REAL
);
CREATE TABLE IF NOT EXISTS signals (
    id INTEGER PRIMARY KEY, ts REAL, mode TEXT, exchange_id TEXT, race TEXT, party TEXT, side TEXT,
    fair REAL, spread REAL, our_bid REAL, our_ask REAL, edge REAL, need REAL, qty INTEGER,
    decision TEXT, reason TEXT
);
CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY, ts REAL, kind TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS blocks (exchange_id TEXT PRIMARY KEY, ts REAL, reason TEXT);
"""


class Ledger:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path), timeout=10, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def add_order(self, **o) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO orders (order_id, ts, mode, exchange_id, race, party, side, action, qty,"
            " limit_price, fair, edge, status, filled, avg_price, closed_ts)"
            " VALUES (:order_id, :ts, :mode, :exchange_id, :race, :party, :side, :action, :qty,"
            " :limit_price, :fair, :edge, :status, :filled, :avg_price, :closed_ts)",
            {"closed_ts": None, **o})
        self.conn.commit()

    def close_order(self, order_id: str, filled: int, avg_price: float | None) -> None:
        self.conn.execute("UPDATE orders SET status='closed', filled=?, avg_price=?, closed_ts=? WHERE order_id=?",
                          (filled, avg_price, time.time(), order_id))
        self.conn.commit()

    def open_orders(self, mode: str) -> list[dict]:
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM orders WHERE status='open' AND mode=? ORDER BY ts", (mode,))]

    def orders(self, mode: str, limit: int = 100) -> list[dict]:
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM orders WHERE mode=? ORDER BY ts DESC LIMIT ?", (mode, limit))]

    def signal(self, **s) -> None:
        self.conn.execute(
            "INSERT INTO signals (ts, mode, exchange_id, race, party, side, fair, spread, our_bid, our_ask,"
            " edge, need, qty, decision, reason) VALUES (:ts, :mode, :exchange_id, :race, :party, :side,"
            " :fair, :spread, :our_bid, :our_ask, :edge, :need, :qty, :decision, :reason)", s)
        self.conn.commit()

    def event(self, kind: str, detail: str) -> None:
        self.conn.execute("INSERT INTO events (ts, kind, detail) VALUES (?,?,?)", (time.time(), kind, detail))
        self.conn.commit()

    def blocked(self) -> dict[str, dict]:
        """Markets the engine must not trade (e.g. squared off by hand from the dashboard)."""
        return {r["exchange_id"]: dict(r) for r in self.conn.execute("SELECT * FROM blocks")}

    def events(self, limit: int = 50) -> list[dict]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,))]

    def positions(self, mode: str) -> dict[tuple[str, str], dict]:
        """(exchange, side) -> held shares, average cost, realized P&L (average-cost method)."""
        rows = self.conn.execute(
            "SELECT * FROM orders WHERE mode=? AND filled > 0 ORDER BY COALESCE(closed_ts, ts)", (mode,))
        out: dict[tuple[str, str], dict] = defaultdict(lambda: {"held": 0, "cost": 0.0, "realized": 0.0})
        for r in rows:
            key = (r["exchange_id"], r["side"])
            p = out[key]
            p.update(race=r["race"], party=r["party"], exchange_id=r["exchange_id"], side=r["side"])
            price = r["avg_price"] if r["avg_price"] is not None else r["limit_price"]
            if r["action"] == "buy":
                p["held"] += r["filled"]
                p["cost"] += r["filled"] * price
            else:
                qty = min(r["filled"], p["held"])
                avg = p["cost"] / p["held"] if p["held"] else 0.0
                p["realized"] += qty * (price - avg)
                p["cost"] -= qty * avg
                p["held"] -= qty
        for p in out.values():
            p["avg_cost"] = p["cost"] / p["held"] if p["held"] else None
        return dict(out)
