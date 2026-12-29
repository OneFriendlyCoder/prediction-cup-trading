"""Rolling per-leg statistics from the live feed, and market selection.

Each leg keeps a window of best-bid/ask samples (one per change) and trades. From those:
  flow       shares/h and notional/h
  spread     time-weighted spread, % of time >= 3 ticks
  depth      time-weighted size at the best prices
  jumps      mid moves of >= 3 ticks between updates, per hour
  volatility std-dev of the mid over the last few minutes, in ticks
"""
from __future__ import annotations

import math
import sqlite3
import statistics
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

MAX_GAP_S = 300.0


@dataclass
class LegStats:
    tob: deque = field(default_factory=deque)       # (ts, bid, bid_qty, ask, ask_qty)
    trades: deque = field(default_factory=deque)    # (ts, price, qty)

    def add_tob(self, ts: float, bid, bid_qty, ask, ask_qty) -> None:
        self.tob.append((ts, bid, bid_qty, ask, ask_qty))

    def add_trade(self, ts: float, price, qty) -> None:
        if price is not None and qty:
            self.trades.append((ts, float(price), abs(float(qty))))

    def prune(self, now: float, window_s: float) -> None:
        cutoff = now - window_s
        # Keep one sample before the cutoff so time-weighting starts at the window edge.
        while len(self.tob) > 1 and self.tob[1][0] < cutoff:
            self.tob.popleft()
        while self.trades and self.trades[0][0] < cutoff:
            self.trades.popleft()

    def mids(self, since: float) -> list[tuple[float, float]]:
        return [(ts, (b + a) / 2) for ts, b, _, a, _ in self.tob if ts >= since and b is not None and a is not None]

    def mid_at(self, ts: float) -> float | None:
        """Mid of the last sample at or before ts."""
        found = None
        for t, b, _, a, _ in self.tob:
            if t > ts:
                break
            if b is not None and a is not None:
                found = (b + a) / 2
        return found

    def volatility_ticks(self, now: float, window_s: float, tick: float) -> float:
        values = [m for _, m in self.mids(now - window_s)]
        if len(values) < 3:
            return 0.0
        return statistics.pstdev(values) / tick

    def summary(self, now: float, window_s: float, tick: float) -> dict:
        rows = [r for r in self.tob if r[0] >= now - window_s] or list(self.tob)[-1:]
        if not rows:
            return {}
        start = max(rows[0][0], now - window_s)
        hours = max((now - start) / 3600.0, 1e-6)
        weight = spread_w = wide_w = bidq_w = askq_w = 0.0
        jumps, last_mid = 0, None
        wide = 3 * tick - 1e-9
        for i, (ts, b, bq, a, aq) in enumerate(rows):
            nxt = rows[i + 1][0] if i + 1 < len(rows) else now
            w = min(max(nxt - max(ts, start), 0.0), MAX_GAP_S)
            if b is None or a is None:
                continue
            spread = a - b
            weight += w
            spread_w += spread * w
            wide_w += w if spread >= wide else 0.0
            bidq_w += (bq or 0) * w
            askq_w += (aq or 0) * w
            mid = (a + b) / 2
            if last_mid is not None and abs(mid - last_mid) >= wide:
                jumps += 1
            last_mid = mid
        trades = [t for t in self.trades if t[0] >= now - window_s]
        volume = sum(q for _, _, q in trades)
        return {
            "hours": hours,
            "volume_per_h": volume / hours,
            "notional_per_h": sum(p * q for _, p, q in trades) / hours,
            "trades_per_h": len(trades) / hours,
            "tw_spread": spread_w / weight if weight else None,
            "pct_wide": 100.0 * wide_w / weight if weight else 0.0,
            "tw_bid_qty": bidq_w / weight if weight else 0.0,
            "tw_ask_qty": askq_w / weight if weight else 0.0,
            "jumps_per_h": jumps / hours,
        }


def bootstrap_from_recorder(db_path: Path, since: float) -> dict[str, LegStats]:
    """Seed stats from a recorded-market SQLite (tob / trades tables), if one is present."""
    stats: dict[str, LegStats] = {}
    if not db_path.exists():
        return stats
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10)
    try:
        for ex, ts, b, bq, a, aq in conn.execute(
            "SELECT exchange_id, ts, best_bid, bid_qty, best_ask, ask_qty FROM tob WHERE ts >= ? ORDER BY ts",
            (since,)):
            stats.setdefault(str(ex), LegStats()).add_tob(ts, b, bq, a, aq)
        for ex, price, qty, ts in conn.execute(
            "SELECT exchange_id, price, qty, received_ts FROM trades WHERE received_ts >= ?", (since,)):
            stats.setdefault(str(ex), LegStats()).add_trade(ts, price, qty)
    except sqlite3.Error:
        return {}
    finally:
        conn.close()
    return stats


def score_leg(summary: dict) -> float:
    return summary["notional_per_h"] * (summary["pct_wide"] / 100.0) / (1.0 + summary["jumps_per_h"])


def select_markets(
    summaries: dict[str, dict],
    current_spread_ticks: dict[str, int | None],
    mids: dict[str, float | None],
    meta: dict[str, dict],
    excluded_groups: set[str],
    dropped: set[str],
    cfg,
    blocked: dict[str, str] | None = None,
    diag: dict[str, int] | None = None,
) -> list[tuple[str, float, str]]:
    """Top legs passing every filter, at most one per race: [(exchange_id, score, reason)].

    blocked: legs that cannot be quoted right now (e.g. race prices disagree) -> skipped.
    diag:    if given, filled with how many legs failed each filter (for logging).
    """
    blocked = blocked or {}
    if diag is not None:
        diag.clear()

    def miss(key: str) -> None:
        if diag is not None:
            diag[key] = diag.get(key, 0) + 1

    candidates = []
    for ex, s in summaries.items():
        m = meta.get(ex)
        if not m or not s:
            continue
        if m["group_id"] in excluded_groups:
            miss("race has existing positions")
            continue
        if ex in dropped:
            miss("dropped (toxic)")
            continue
        spread = current_spread_ticks.get(ex)
        mid = mids.get(ex)
        checks = [
            (spread is not None and spread >= cfg.min_market_spread_ticks, "spread now"),
            (s["pct_wide"] >= cfg.min_pct_wide, "% wide"),
            (s["volume_per_h"] >= cfg.min_volume_per_h, "volume"),
            (s["notional_per_h"] >= cfg.min_notional_per_h, "notional"),
            (s["jumps_per_h"] <= cfg.max_jumps_per_h, "jumps"),
            (mid is not None and cfg.price_low <= mid <= cfg.price_high, "price band"),
        ]
        failed = [name for ok, name in checks if not ok]
        for name in failed:
            miss(name)
        if failed:
            continue
        if ex in blocked:
            miss(blocked[ex])
            continue
        candidates.append((ex, score_leg(s)))
    candidates.sort(key=lambda c: c[1], reverse=True)
    chosen, races = [], set()
    for ex, score in candidates:
        group = meta[ex]["group_id"]
        if group in races:
            continue
        races.add(group)
        chosen.append((ex, round(score, 2), "selected"))
        if len(chosen) >= cfg.max_markets:
            break
    return chosen


def ceil_ticks(value: float) -> int:
    return int(math.ceil(value - 1e-9))
