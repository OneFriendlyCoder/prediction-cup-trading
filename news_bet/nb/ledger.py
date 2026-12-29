"""SQLite ledger: every story seen and the model's verdict, every order, events."""
from __future__ import annotations

import json
import sqlite3
import time
from collections import defaultdict
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS stories (
    id TEXT PRIMARY KEY, seen_ts REAL, published_ts REAL, title TEXT, source TEXT, link TEXT,
    races TEXT, decision TEXT, outcome TEXT, latency_s REAL
);
CREATE TABLE IF NOT EXISTS orders (
    order_id TEXT PRIMARY KEY, ts REAL, mode TEXT, story_id TEXT, exchange_id TEXT, race TEXT, party TEXT,
    code TEXT, side TEXT, action TEXT, qty INTEGER, limit_price REAL, filled INTEGER, avg_price REAL,
    target REAL, reason TEXT
);
CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY, ts REAL, kind TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS spikes (
    id INTEGER PRIMARY KEY, ts REAL, exchange_id TEXT, race TEXT, party TEXT, ref REAL, now REAL,
    move REAL, volume REAL, headlines INTEGER, verdict TEXT, decision TEXT
);
"""


class Ledger:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path), timeout=30)
        self.conn.execute("PRAGMA journal_mode=WAL")      # the dashboard reads while we write
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        if "strategy" not in {r[1] for r in self.conn.execute("PRAGMA table_info(orders)")}:
            self.conn.execute("ALTER TABLE orders ADD COLUMN strategy TEXT DEFAULT 'news'")

    def seen(self) -> set[str]:
        return {r[0] for r in self.conn.execute("SELECT id FROM stories")}

    def story(self, s: dict, races: list[str], decision: dict | None, outcome: str, latency: float | None) -> None:
        self.conn.execute("INSERT OR REPLACE INTO stories VALUES (?,?,?,?,?,?,?,?,?,?)",
                          (s["id"], time.time(), s.get("published_ts"), s["title"], s.get("source"), s.get("link"),
                           json.dumps(races), json.dumps(decision) if decision else None, outcome, latency))
        self.conn.commit()

    def order(self, **o) -> None:
        o.setdefault("strategy", "news")
        self.conn.execute(
            "INSERT OR REPLACE INTO orders (order_id, ts, mode, story_id, exchange_id, race, party, code, side, action,"
            " qty, limit_price, filled, avg_price, target, reason, strategy) VALUES (:order_id,:ts,:mode,:story_id,"
            ":exchange_id,:race,:party,:code,:side,:action,:qty,:limit_price,:filled,:avg_price,:target,:reason,:strategy)", o)
        self.conn.commit()

    def spike(self, **s) -> None:
        self.conn.execute("INSERT INTO spikes (ts, exchange_id, race, party, ref, now, move, volume, headlines, verdict,"
                          " decision) VALUES (:ts,:exchange_id,:race,:party,:ref,:now,:move,:volume,:headlines,:verdict,"
                          ":decision)", s)
        self.conn.commit()

    def event(self, kind: str, detail: str) -> None:
        self.conn.execute("INSERT INTO events (ts, kind, detail) VALUES (?,?,?)", (time.time(), kind, detail))
        self.conn.commit()

    def rows(self, sql: str, args=()) -> list[dict]:
        return [dict(r) for r in self.conn.execute(sql, args)]

    def positions(self, mode: str) -> dict[tuple[str, str], dict]:
        """(exchange, side) -> held, cost, avg_cost, realized, target, opened_ts, race, party, code, story_id."""
        out: dict = defaultdict(lambda: {"held": 0, "cost": 0.0, "realized": 0.0, "realized_today": 0.0})
        day = time.time() - (time.time() % 86400)
        for r in self.conn.execute("SELECT * FROM orders WHERE mode=? AND filled > 0 ORDER BY ts", (mode,)):
            p = out[(r["exchange_id"], r["side"])]
            if r["action"] == "buy":
                if p["held"] == 0:
                    p.update(opened_ts=r["ts"], story_id=r["story_id"], strategy=r["strategy"] or "news")
                p.update(race=r["race"], party=r["party"], code=r["code"], target=r["target"],
                         exchange_id=r["exchange_id"], side=r["side"])
                p["held"] += r["filled"]
                p["cost"] += r["filled"] * r["avg_price"]
            else:
                qty = min(r["filled"], p["held"])
                avg = p["cost"] / p["held"] if p["held"] else 0.0
                pnl = qty * (r["avg_price"] - avg)
                p["realized"] += pnl
                p["realized_today"] += pnl if r["ts"] >= day else 0.0
                p["cost"] -= qty * avg
                p["held"] -= qty
        for p in out.values():
            p["avg_cost"] = p["cost"] / p["held"] if p["held"] else None
        return dict(out)
