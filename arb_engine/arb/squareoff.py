"""Square off a race: sell every share that is NOT part of a complete set.

A race is hedged when it holds the same number of NO shares on every party market
(those complete sets pay out whoever wins). Anything beyond that is a directional bet:
  - extra NO shares on some legs (a leg-2 miss left one side alone)
  - any YES shares
Squaring off sells exactly those extra shares at the best bids now, and leaves the
complete sets untouched.

plan_square_off() is pure (positions + books in, plan out) so it can be previewed and
tested; execute_square_off() re-plans from fresh API data before sending anything.
"""
from __future__ import annotations

import logging
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any

from .books import fetch_exchange_book
from .client import ApiError
from .detector import sell_ladder, walk_single
from .executor import side_price_from_fill
from .models import ExchangeBook, to_tick

log = logging.getLogger(__name__)


def plan_square_off(
    group_id: str,
    positions: list[dict],
    markets: dict[str, dict],
    books: dict[str, ExchangeBook],
) -> dict[str, Any]:
    """markets: exchange_id -> {group_id, party, race, ...}; positions: API position rows."""
    legs = [eid for eid, meta in markets.items() if meta.get("group_id") == group_id]
    held = {str(p["exchangeId"]): p for p in positions if str(p["exchangeId"]) in legs}
    race = next((markets[e].get("race") for e in legs), group_id)

    no_qty = {e: max(0, int(round(-float(held[e]["quantity"])))) if e in held else 0 for e in legs}
    yes_qty = {e: max(0, int(round(float(held[e]["quantity"])))) if e in held else 0 for e in legs}
    sets = min(no_qty.values()) if legs else 0

    orders = []
    for exchange_id in legs:
        for side, qty in (("no", no_qty[exchange_id] - sets), ("yes", yes_qty[exchange_id])):
            if qty <= 0:
                continue
            book = books.get(exchange_id)
            ladder = sell_ladder(book, side) if book else []
            filled, proceeds, worst = walk_single(ladder, qty)
            avg_cost = float(held[exchange_id]["avgCost"]) if exchange_id in held else 0.0
            orders.append({
                "exchange_id": exchange_id,
                "party": markets[exchange_id].get("party", "?"),
                "side": side,
                "action": "sell",
                "qty": qty,
                "avg_cost": avg_cost,
                "limit": to_tick(worst) if worst is not None else None,
                "best_price": ladder[0].price if ladder else None,
                "est_proceeds": round(proceeds, 4),
                "est_pnl": round(proceeds - filled * avg_cost, 4),
                "liquidity_ok": filled >= qty,
            })
    return {
        "group_id": group_id,
        "race": race,
        "sets_kept": sets,
        "orders": orders,
        "est_proceeds": round(sum(o["est_proceeds"] for o in orders), 4),
        "est_pnl": round(sum(o["est_pnl"] for o in orders), 4),
        "ok": bool(orders) and all(o["liquidity_ok"] for o in orders),
        "message": "" if orders else "Nothing to square off: this race holds only complete sets.",
    }


def record_manual_orders(db_path: Path, order_ids) -> None:
    """Order ids sent by hand (dashboard square-offs, trades, unwinds). Other strategies (the
    market maker's fill attribution) use this to know these fills are not theirs."""
    ids = [str(o) for o in order_ids if o]
    if not ids:
        return
    try:
        conn = sqlite3.connect(str(db_path), timeout=30)
        conn.execute("CREATE TABLE IF NOT EXISTS manual_orders (order_id TEXT PRIMARY KEY, ts REAL)")
        conn.executemany("INSERT OR IGNORE INTO manual_orders (order_id, ts) VALUES (?, ?)",
                         [(o, time.time()) for o in ids])
        conn.commit()
        conn.close()
    except sqlite3.Error as exc:
        log.warning("could not record manual order ids: %s", exc)


def _record(db_path: Path, group_id: str, pnl: float, detail: str) -> None:
    """Attach a flattened_manual outcome to the latest opportunity for this race."""
    try:
        conn = sqlite3.connect(str(db_path), timeout=10)
        row = conn.execute(
            "SELECT MAX(id) FROM opportunities WHERE group_id = ?", (group_id,)
        ).fetchone()
        if row and row[0] is not None:
            conn.execute(
                "INSERT INTO outcomes (opportunity_id, ts, status, sets, expected_pnl, detail) "
                "VALUES (?, ?, 'flattened_manual', 0, ?, ?)",
                (row[0], time.time(), round(pnl, 4), detail),
            )
            conn.commit()
        conn.close()
    except sqlite3.Error as exc:
        log.warning("could not record square-off in ledger: %s", exc)


def execute_square_off(
    client,
    tournament: dict,
    group_id: str,
    markets: dict[str, dict],
    db_path: Path,
    depth: int = 50,
) -> dict[str, Any]:
    tid = str(tournament["id"])
    legs = [eid for eid, meta in markets.items() if meta.get("group_id") == group_id]
    if not legs:
        return {"ok": False, "message": f"Unknown race {group_id}."}

    open_orders = client.get("/orders", {"status": "open", "tournamentId": tid, "limit": 200})
    busy = [o for o in open_orders.get("data") or [] if str(o.get("exchangeId")) in legs]
    if busy:
        return {"ok": False, "message": "There are resting orders on this race (the engine may be "
                                         "mid-trade). Try again in a minute."}

    positions = client.get(f"/tournaments/{tournament['slug']}/portfolio/positions").get("positions") or []
    books = {e: fetch_exchange_book(client, e, tid, depth) for e in legs}
    plan = plan_square_off(group_id, positions, markets, books)
    if not plan["orders"]:
        return {**plan, "ok": False, "results": []}
    if not plan["ok"]:
        return {**plan, "ok": False, "results": [],
                "message": "Not enough bids to sell everything at once; nothing was sent."}

    results, pnl = [], 0.0
    for order in plan["orders"]:
        body = {
            "idempotencyKey": f"squareoff-{uuid.uuid4()}",
            "exchangeId": order["exchange_id"],
            "side": order["side"],
            "action": "sell",
            "quantity": order["qty"],
            "price": order["limit"],
            "tournamentId": tid,
        }
        try:
            response = client.post("/orders", body)
        except ApiError as exc:
            results.append({**order, "filled": 0, "error": str(exc)})
            continue
        filled = int(round(abs(float(response.get("quantityTraded") or 0))))
        proceeds = abs(float(response.get("totalCost") or 0))
        if response.get("open"):
            client.post("/orders/cancel-all", {"exchangeId": order["exchange_id"], "tournamentId": tid})
            report = client.get(f"/orders/{response.get('orderId')}/fills", {"limit": 1})
            filled = int(round(abs(float(report.get("totalQuantityFilled") or 0))))
            proceeds = filled * side_price_from_fill(order["side"], report.get("avgFillPrice"), order["limit"])
        realized = proceeds - filled * order["avg_cost"]
        pnl += realized
        results.append({**order, "filled": filled, "proceeds": round(proceeds, 4),
                        "realized_pnl": round(realized, 4), "order_id": response.get("orderId")})

    complete = all(r.get("filled") == r["qty"] for r in results)
    detail = "; ".join(
        f"sell {r.get('filled', 0)}/{r['qty']} {r['side'].upper()} on {r['party']} @ {r['limit']}"
        for r in results
    )
    record_manual_orders(db_path, [r.get("order_id") for r in results])
    _record(db_path, group_id, pnl, f"dashboard square-off: {detail}")
    log.info("square-off %s: %s (realized %+.2f)", group_id, detail, pnl)
    return {**plan, "ok": complete, "results": results, "realized_pnl": round(pnl, 4),
            "message": "Squared off." if complete else "Partly squared off: check the remaining position."}
