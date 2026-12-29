"""SQLite ledger for the market maker (data/mm.sqlite)."""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS quotes (
    id INTEGER PRIMARY KEY, ts REAL, exchange_id TEXT, best_bid REAL, best_ask REAL, fair REAL,
    bid REAL, bid_size INTEGER, ask REAL, ask_size INTEGER, width_ticks INTEGER, floor_ticks INTEGER,
    skew_ticks INTEGER, pos INTEGER, mode TEXT, reason TEXT
);
CREATE TABLE IF NOT EXISTS fills (
    id INTEGER PRIMARY KEY, ts REAL, order_id TEXT, exchange_id TEXT, kind TEXT, price REAL, qty INTEGER,
    fair REAL, simulated INTEGER, m30 REAL, m60 REAL
);
CREATE TABLE IF NOT EXISTS pnl (
    id INTEGER PRIMARY KEY, ts REAL, total REAL, spread REAL, inventory REAL, gross_pos INTEGER
);
CREATE TABLE IF NOT EXISTS orders (
    order_id TEXT PRIMARY KEY, ts REAL, exchange_id TEXT, kind TEXT, price REAL, qty INTEGER
);
CREATE TABLE IF NOT EXISTS order_kinds (
    order_id TEXT PRIMARY KEY, kind TEXT, action TEXT, side TEXT
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY, ts REAL, kind TEXT, exchange_id TEXT, detail TEXT
);
CREATE TABLE IF NOT EXISTS fill_cache (
    id TEXT PRIMARY KEY, order_id TEXT, exchange_id TEXT, market_id TEXT, price REAL, quantity REAL,
    side TEXT, filled_at TEXT, filled_ts REAL
);
CREATE INDEX IF NOT EXISTS fill_cache_ts ON fill_cache (filled_ts);
CREATE TABLE IF NOT EXISTS fill_sync (key TEXT PRIMARY KEY, value REAL);
"""


class Ledger:
    def __init__(self, path: Path | str):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path), timeout=30)
        self.conn.executescript(SCHEMA)
        self.recent_events: list[dict] = []

    def quote(self, ts: float, exchange_id: str, plan, pos: int, mode: str) -> None:
        self.conn.execute(
            "INSERT INTO quotes (ts, exchange_id, best_bid, best_ask, fair, bid, bid_size, ask, ask_size, "
            "width_ticks, floor_ticks, skew_ticks, pos, mode, reason) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (ts, exchange_id, plan.best_bid, plan.best_ask, plan.fair, plan.bid, plan.bid_size, plan.ask,
             plan.ask_size, plan.width_ticks, plan.floor_ticks, plan.skew_ticks, pos, mode, plan.reason))

    def fill(self, ts: float, order_id: str, exchange_id: str, kind: str, price: float, qty: int,
             fair: float | None, simulated: bool) -> int:
        cur = self.conn.execute(
            "INSERT INTO fills (ts, order_id, exchange_id, kind, price, qty, fair, simulated) "
            "VALUES (?,?,?,?,?,?,?,?)", (ts, order_id, exchange_id, kind, price, qty, fair, int(simulated)))
        return int(cur.lastrowid or 0)

    def order(self, ts: float, order_id: str, spec) -> None:
        self.conn.execute("INSERT OR IGNORE INTO orders (order_id, ts, exchange_id, kind, price, qty) "
                          "VALUES (?,?,?,?,?,?)", (order_id, ts, spec.exchange_id, spec.kind, spec.price, spec.qty))
        self.conn.commit()

    def order_ids(self) -> set[str]:
        return {r[0] for r in self.conn.execute("SELECT order_id FROM orders")}

    def kinds(self) -> dict[str, str]:
        """Direction of every order we know: our quotes, plus looked-up legacy orders."""
        out = {r[0]: r[1] for r in self.conn.execute("SELECT order_id, kind FROM order_kinds")}
        out.update({r[0]: r[1] for r in self.conn.execute("SELECT order_id, kind FROM orders")})
        return out

    def add_kind(self, order_id: str, kind: str, action: str, side: str) -> None:
        self.conn.execute("INSERT OR REPLACE INTO order_kinds (order_id, kind, action, side) VALUES (?,?,?,?)",
                          (order_id, kind, action, side))
        self.conn.commit()

    def order_anchors(self) -> dict[str, list[float]]:
        """exchange -> sorted times we placed live orders there (for orphan-fill attribution)."""
        out: dict[str, list[float]] = {}
        for ex, ts in self.conn.execute("SELECT exchange_id, ts FROM orders WHERE ts IS NOT NULL ORDER BY ts"):
            out.setdefault(str(ex), []).append(float(ts))
        return out

    # ---- fill cache (exchange fill history, synced incrementally) ----------------------

    def cache_fills(self, fills: list[dict]) -> int:
        from .accounting import iso_to_ts
        before = self.conn.total_changes
        self.conn.executemany(
            "INSERT OR IGNORE INTO fill_cache (id, order_id, exchange_id, market_id, price, quantity, side,"
            " filled_at, filled_ts) VALUES (?,?,?,?,?,?,?,?,?)",
            [(str(f.get("id")), str(f.get("orderId")), str(f.get("exchangeId")), str(f.get("marketId")),
              f.get("price"), f.get("quantity"), f.get("side"), f.get("filledAt"), iso_to_ts(f.get("filledAt")))
             for f in fills if f.get("id") is not None])
        self.conn.commit()
        return self.conn.total_changes - before

    def cached_fills(self, since_ts: float) -> list[dict]:
        cols = ("id", "orderId", "exchangeId", "marketId", "price", "quantity", "side", "filledAt")
        return [dict(zip(cols, r)) for r in self.conn.execute(
            "SELECT id, order_id, exchange_id, market_id, price, quantity, side, filled_at FROM fill_cache"
            " WHERE filled_ts >= ? ORDER BY filled_ts", (since_ts,))]

    def backfilled_exchanges(self) -> set[str]:
        return {k[3:] for (k,) in self.conn.execute("SELECT key FROM fill_sync WHERE key LIKE 'ex:%'")}

    def mark_backfilled(self, exchange_id: str, ts: float) -> None:
        self.conn.execute("INSERT OR REPLACE INTO fill_sync (key, value) VALUES (?,?)", (f"ex:{exchange_id}", ts))
        self.conn.commit()

    def fills_synced_at(self) -> float | None:
        row = self.conn.execute("SELECT value FROM fill_sync WHERE key='tournament'").fetchone()
        return row[0] if row else None

    def set_fills_synced_at(self, ts: float) -> None:
        self.conn.execute("INSERT OR REPLACE INTO fill_sync (key, value) VALUES ('tournament', ?)", (ts,))
        self.conn.commit()

    def first_order_ts(self) -> float | None:
        row = self.conn.execute("SELECT MIN(ts) FROM orders").fetchone()
        return row[0] if row and row[0] is not None else None

    def quoted_exchanges(self) -> set[str]:
        return {r[0] for r in self.conn.execute("SELECT DISTINCT exchange_id FROM quotes WHERE bid IS NOT NULL OR ask IS NOT NULL")}

    def markout(self, fill_row: int, m30: float | None, m60: float | None) -> None:
        self.conn.execute("UPDATE fills SET m30 = ?, m60 = ? WHERE id = ?", (m30, m60, fill_row))

    def pnl(self, ts: float, total: float, spread: float, gross_pos: int) -> None:
        self.conn.execute("INSERT INTO pnl (ts, total, spread, inventory, gross_pos) VALUES (?,?,?,?,?)",
                          (ts, total, spread, total - spread, gross_pos))

    def event(self, kind: str, exchange_id: str = "", detail: str = "") -> None:
        ts = time.time()
        self.conn.execute("INSERT INTO events (ts, kind, exchange_id, detail) VALUES (?,?,?,?)",
                          (ts, kind, exchange_id, detail[:1000]))
        self.recent_events.append({"ts": ts, "kind": kind, "exchange_id": exchange_id, "detail": detail[:300]})
        self.recent_events = self.recent_events[-40:]

    def commit(self) -> None:
        self.conn.commit()


def write_state(path: Path, state: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, default=str))
    tmp.replace(path)
