"""SQLite record of every opportunity, decision, order request/response and outcome."""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

from .models import Opportunity

SCHEMA = """
CREATE TABLE IF NOT EXISTS opportunities (
    id INTEGER PRIMARY KEY,
    signature TEXT UNIQUE,
    group_id TEXT,
    label TEXT,
    kind TEXT,
    first_seen REAL,
    last_seen REAL,
    sightings INTEGER,
    available_qty INTEGER,
    available_cost REAL,
    available_profit REAL,
    marginal_edge REAL,
    sized_qty INTEGER,
    sized_cost REAL,
    sized_profit REAL,
    legs_json TEXT,
    decision TEXT,
    reason TEXT
);
CREATE TABLE IF NOT EXISTS executions (
    id INTEGER PRIMARY KEY,
    opportunity_id INTEGER,
    ts REAL,
    phase TEXT,
    idempotency_key TEXT,
    request_json TEXT,
    response_json TEXT,
    status TEXT,
    detail TEXT
);
CREATE TABLE IF NOT EXISTS fills (
    id INTEGER PRIMARY KEY,
    execution_id INTEGER,
    exchange_id TEXT,
    side TEXT,
    order_id TEXT,
    filled INTEGER,
    avg_price REAL
);
CREATE TABLE IF NOT EXISTS realized (
    id INTEGER PRIMARY KEY,
    ts REAL,
    group_id TEXT,
    source TEXT,
    amount REAL,
    detail TEXT
);
CREATE TABLE IF NOT EXISTS outcomes (
    id INTEGER PRIMARY KEY,
    opportunity_id INTEGER,
    ts REAL,
    status TEXT,
    sets INTEGER,
    expected_pnl REAL,
    detail TEXT
);
"""


def _legs_json(opp: Opportunity | None) -> str:
    if opp is None:
        return "[]"
    return json.dumps([leg.__dict__ for leg in opp.legs])


class Ledger:
    def __init__(self, path: Path | str):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        # The engine and the dashboard share this file: WAL lets readers and the writer work at
        # the same time, and the 30 s timeout rides out the other process's commits.
        self.conn = sqlite3.connect(str(path), timeout=30)
        if str(path) != ":memory:":
            self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def record_opportunity(
        self,
        label: str,
        available: Opportunity,
        sized: Opportunity | None,
        decision: str,
        reason: str | None,
        now: float | None = None,
    ) -> int:
        """Insert a new opportunity, or bump the sighting count if it is unchanged."""
        now = now or time.time()
        signature = (
            f"{available.group_id}|{available.kind}|{available.qty}|{available.total_cost:.4f}"
        )
        row = self.conn.execute(
            "SELECT id FROM opportunities WHERE signature = ?", (signature,)
        ).fetchone()
        if row is not None and decision != "execute":
            self.conn.execute(
                "UPDATE opportunities SET last_seen = ?, sightings = sightings + 1, "
                "decision = ?, reason = ? WHERE id = ?",
                (now, decision, reason, row["id"]),
            )
            self.conn.commit()
            return int(row["id"])
        if row is not None:
            signature = f"{signature}|{now}"
        cursor = self.conn.execute(
            "INSERT INTO opportunities (signature, group_id, label, kind, first_seen, last_seen, "
            "sightings, available_qty, available_cost, available_profit, marginal_edge, sized_qty, "
            "sized_cost, sized_profit, legs_json, decision, reason) "
            "VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                signature,
                available.group_id,
                label,
                available.kind,
                now,
                now,
                available.qty,
                available.total_cost,
                available.profit,
                available.marginal_edge,
                sized.qty if sized else 0,
                sized.total_cost if sized else 0.0,
                sized.profit if sized else 0.0,
                _legs_json(sized or available),
                decision,
                reason,
            ),
        )
        self.conn.commit()
        return int(cursor.lastrowid)

    def record_execution(
        self,
        opportunity_id: int,
        phase: str,
        key: str | None,
        request: dict | None,
        response: object,
        status: str,
        detail: str = "",
    ) -> int:
        cursor = self.conn.execute(
            "INSERT INTO executions (opportunity_id, ts, phase, idempotency_key, request_json, "
            "response_json, status, detail) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                opportunity_id,
                time.time(),
                phase,
                key,
                json.dumps(request),
                json.dumps(response, default=str),
                status,
                detail,
            ),
        )
        self.conn.commit()
        return int(cursor.lastrowid)

    def record_fills(self, execution_id: int, fills) -> None:
        self.conn.executemany(
            "INSERT INTO fills (execution_id, exchange_id, side, order_id, filled, avg_price) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [
                (execution_id, f.exchange_id, f.side, f.order_id, f.filled, f.avg_price)
                for f in fills
            ],
        )
        self.conn.commit()

    def record_outcome(
        self, opportunity_id: int, status: str, sets: int, expected_pnl: float | None, detail: str
    ) -> None:
        self.conn.execute(
            "INSERT INTO outcomes (opportunity_id, ts, status, sets, expected_pnl, detail) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (opportunity_id, time.time(), status, sets, expected_pnl, detail),
        )
        self.conn.commit()

    def record_realized(self, group_id: str, source: str, amount: float, detail: str) -> None:
        """Realized P&L vs cost from the arb engine's own sells (unwinds); see own_realized()."""
        self.conn.execute("INSERT INTO realized (ts, group_id, source, amount, detail) VALUES (?, ?, ?, ?, ?)",
                          (time.time(), group_id, source, round(amount, 4), detail))
        self.conn.commit()

    def summary(self) -> dict:
        q = self.conn.execute
        opportunities = q(
            "SELECT kind, COUNT(*) AS n, SUM(sightings) AS sightings, "
            "SUM(available_profit) AS available_profit, "
            "AVG(last_seen - first_seen) AS avg_lifetime_s "
            "FROM opportunities GROUP BY kind"
        ).fetchall()
        decisions = q(
            "SELECT decision, reason, COUNT(*) AS n FROM opportunities "
            "GROUP BY decision, reason ORDER BY n DESC LIMIT 15"
        ).fetchall()
        outcomes = q(
            "SELECT status, COUNT(*) AS n, SUM(sets) AS sets, SUM(expected_pnl) AS pnl "
            "FROM outcomes GROUP BY status"
        ).fetchall()
        return {
            "opportunities": [dict(row) for row in opportunities],
            "decisions": [dict(row) for row in decisions],
            "outcomes": [dict(row) for row in outcomes],
        }


def own_realized(db_path) -> dict:
    """The arb engine's realized P&L from its own records (P&L vs cost of what it sold):
      - square-offs and pre-2026-10-03 dashboard unwinds: outcomes 'flattened_manual'
      - repair unwinds (a set that could not be completed, first leg sold back): 'repaired' / 'unwind:'
      - unwinds (auto and dashboard): the realized table
    The site books sells oldest-shares-first across strategies, so the account's residual differs
    from this when strategies share a market; the dashboard shows that gap as an allocation difference."""
    conn = sqlite3.connect(str(db_path), timeout=10)
    try:
        q = lambda sql: conn.execute(sql).fetchone()[0] or 0.0
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        parts = {
            "square_offs": q("SELECT SUM(expected_pnl) FROM outcomes WHERE status = 'flattened_manual'") if "outcomes" in tables else 0.0,
            "repair_unwinds": q("SELECT SUM(expected_pnl) FROM outcomes WHERE status = 'repaired' AND detail LIKE 'unwind:%'") if "outcomes" in tables else 0.0,
            "unwinds": q("SELECT SUM(amount) FROM realized") if "realized" in tables else 0.0,
        }
    finally:
        conn.close()
    parts = {k: round(v, 4) for k, v in parts.items()}
    parts["total"] = round(sum(parts.values()), 4)
    return parts
