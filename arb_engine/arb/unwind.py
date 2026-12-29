"""Unwinding arbitrage sets to free capital.

A set = one NO share on every party in a race. It cost us `cost` (sum of the legs' NO prices)
and pays `payout` = legs - 1 at settlement, so holding it locks `payout - cost`.

Selling a set back means selling one NO on every leg at the bids:
    set bid (top of book)  = sum over legs of NO bid = sum(1 - YES ask)
    marginal set price     = the j-th share's price summed over legs, walking each book's depth
    P&L of unwinding k sets = proceeds - k x cost        (vs holding: proceeds - k x payout)

Ways to unwind:
  now    sell k sets immediately at the best prices (all legs, immediate-or-cancel)
  watch  sell sets whenever the marginal set price >= a target (e.g. your cost = break even),
         checked every ~30-60 s; only whole sets are sold, leg by leg, thinnest leg first

Only the arbitrage engine's shares are sold: value-bet shares on the same leg are excluded.
"""
from __future__ import annotations

import json
import logging
import math
import threading
import time
import uuid
from pathlib import Path

from .client import ApiError
from .detector import sell_ladder
from .executor import side_price_from_fill
from .models import ExchangeBook

log = logging.getLogger(__name__)
EPS = 1e-9


def set_segments(books: list[ExchangeBook], max_sets: int) -> list[tuple[int, float, list[float]]]:
    """Walk every leg's NO bids together: [(sets, set price, per-leg prices)], best first."""
    ladders = [[[lvl.price, int(math.floor(lvl.qty + EPS))] for lvl in sell_ladder(b, "no")] for b in books]
    ladders = [[l for l in lad if l[1] > 0] for lad in ladders]
    out, done = [], 0
    idx = [0] * len(ladders)
    while done < max_sets:
        if any(i >= len(lad) for i, lad in zip(idx, ladders)):
            break
        levels = [lad[i] for i, lad in zip(idx, ladders)]
        take = min(min(l[1] for l in levels), max_sets - done)
        prices = [l[0] for l in levels]
        out.append((take, round(sum(prices), 6), prices))
        done += take
        for k, l in enumerate(levels):
            l[1] -= take
            if l[1] <= 0:
                idx[k] += 1
    return out


def plan(legs: list[dict], books: dict[str, ExchangeBook], sets: int, min_set_price: float | None = None) -> dict:
    """legs: [{exchange_id, party, qty (arb NO shares), avg_cost}]. Sell up to `sets` sets."""
    n = len(legs)
    cost_per_set = sum(l["avg_cost"] for l in legs)
    payout = n - 1
    segs = set_segments([books[l["exchange_id"]] for l in legs], sets)
    filled, proceeds, worst = 0, 0.0, [0.0] * n
    for count, price, prices in segs:
        if min_set_price is not None and price < min_set_price - EPS:
            break
        filled += count
        proceeds += count * price
        worst = prices
    breakeven = sum(c for c, p, _ in segs if p >= cost_per_set - EPS)
    top = [sell_ladder(books[l["exchange_id"]], "no") for l in legs]
    set_bid = sum(t[0].price for t in top) if all(top) else None
    return {
        "legs": [{**l, "best_bid": (t[0].price if t else None), "best_bid_qty": (t[0].qty if t else 0),
                  "limit": worst[i], "sell_qty": filled} for i, (l, t) in enumerate(zip(legs, top))],
        "sets_held": sets, "n_legs": n, "payout_per_set": payout,
        "cost_per_set": round(cost_per_set, 5), "locked_per_set": round(payout - cost_per_set, 5),
        "set_bid": round(set_bid, 5) if set_bid is not None else None,
        "fill_sets": filled, "proceeds": round(proceeds, 4),
        "avg_set_price": round(proceeds / filled, 5) if filled else None,
        "worst_set_price": round(sum(worst), 5) if filled else None,
        "pnl": round(proceeds - filled * cost_per_set, 4),
        "pnl_vs_holding": round(proceeds - filled * payout, 4),
        "freed": round(proceeds, 4),
        "breakeven_sets": breakeven,
        "min_set_price": min_set_price,
        "depth": [{"sets": c, "set_price": p} for c, p, _ in segs[:12]],
    }


def execute(client, tournament_id: str, plan_: dict) -> dict:
    """Sell plan_['fill_sets'] sets: thinnest leg first, then the rest for what that leg sold.
    Immediate-or-cancel on every order (single-order cancel, so no other strategy is touched)."""
    k = plan_["fill_sets"]
    if k <= 0:
        return {"ok": False, "sold_sets": 0, "message": "Nothing to sell at that price.", "orders": []}
    order = sorted(plan_["legs"], key=lambda l: l["best_bid_qty"])
    results, target = [], k
    for i, leg in enumerate(order):
        qty = target if i else k
        if qty <= 0:
            break
        try:
            resp = client.post("/orders", {
                "idempotencyKey": f"unwind-{uuid.uuid4()}", "exchangeId": leg["exchange_id"], "side": "no",
                "action": "sell", "quantity": qty, "price": round(leg["limit"], 3), "tournamentId": tournament_id})
        except ApiError as exc:
            results.append({**leg, "qty": qty, "filled": 0, "error": str(exc)})
            if i == 0:
                break
            continue
        oid = str(resp.get("orderId"))
        filled = int(round(abs(float(resp.get("quantityTraded") or 0))))
        proceeds = abs(float(resp.get("totalCost") or 0))
        if resp.get("open"):
            try:
                client.delete(f"/orders/{oid}")
            except ApiError as exc:
                log.info("cancel %s: %s", oid, exc)
            report = client.get(f"/orders/{oid}/fills", {"limit": 1})
            filled = int(round(abs(float(report.get("totalQuantityFilled") or 0))))
            proceeds = filled * side_price_from_fill("no", report.get("avgFillPrice"), leg["limit"])
        results.append({"exchange_id": leg["exchange_id"], "party": leg["party"], "qty": qty, "filled": filled,
                        "proceeds": round(proceeds, 4), "avg_cost": leg["avg_cost"], "order_id": oid})
        if i == 0:
            target = filled             # the other legs sell what the thinnest leg sold
    sold = min((r["filled"] for r in results), default=0) if len(results) == len(order) else 0
    proceeds = sum(r.get("proceeds", 0.0) for r in results)
    cost = sum(r["filled"] * r["avg_cost"] for r in results if r.get("filled"))
    leftovers = [r for r in results if r.get("filled", 0) != max((x.get("filled", 0) for x in results), default=0)]
    return {"ok": sold > 0 and not leftovers, "sold_sets": sold, "proceeds": round(proceeds, 4),
            "pnl": round(proceeds - cost, 4), "orders": results,
            "message": (f"Sold {sold} sets for {proceeds:,.2f} (P&L {proceeds - cost:+.2f})."
                        + (" Some legs sold less: the difference is now a one-sided position." if leftovers else ""))}


class Watcher:
    """Background unwinding: sell sets whenever the set price reaches each race's target."""

    def __init__(self, path: Path, poll_s: float = 45.0):
        self.path = path
        self.poll_s = poll_s
        self.lock = threading.Lock()
        try:
            self.watches: dict[str, dict] = json.loads(path.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            self.watches = {}

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.watches, indent=1))

    def add(self, group_id: str, race: str, sets: int, target: float) -> dict:
        with self.lock:
            self.watches[group_id] = {"group_id": group_id, "race": race, "remaining": sets, "target": target,
                                      "created": time.time(), "sold": 0, "proceeds": 0.0, "pnl": 0.0,
                                      "last_check": None, "last_set_price": None, "status": "watching"}
            self.save()
            return self.watches[group_id]

    def cancel(self, group_id: str) -> None:
        with self.lock:
            self.watches.pop(group_id, None)
            self.save()

    def list(self) -> list[dict]:
        with self.lock:
            return [dict(w) for w in self.watches.values()]

    def run(self, check) -> None:
        """check(watch) -> dict with updates; called for each watch in turn."""
        while True:
            for gid in [w["group_id"] for w in self.list()]:
                try:
                    with self.lock:
                        w = dict(self.watches.get(gid) or {})
                    if not w or w.get("status") != "watching":
                        continue
                    update = check(w)
                    with self.lock:
                        if gid in self.watches:
                            self.watches[gid].update(update, last_check=time.time())
                            if self.watches[gid]["remaining"] <= 0:
                                self.watches[gid]["status"] = "done"
                            self.save()
                except Exception:                    # keep watching the others
                    log.exception("unwind watch %s failed", gid)
                time.sleep(2)
            time.sleep(self.poll_s)


# ---- shared helpers: which sets are the arb engine's, auto-unwind rule, ledger record ------

def vb_live_positions(db_path: Path) -> dict[str, dict]:
    """Live value-bet holdings from its ledger: exchange -> {side, held, cost, realized, race, party}."""
    import sqlite3
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
    except sqlite3.Error:
        return {}
    try:
        rows = conn.execute("SELECT exchange_id, side, action, filled, COALESCE(avg_price, limit_price), race, party "
                            "FROM orders WHERE mode='live' AND filled > 0 ORDER BY COALESCE(closed_ts, ts)").fetchall()
    except sqlite3.Error:
        rows = []
    finally:
        conn.close()
    out: dict[str, dict] = {}
    for ex, side, action, filled, price, race, party in rows:
        p = out.setdefault(str(ex), {"side": side, "held": 0, "cost": 0.0, "realized": 0.0,
                                     "race": race, "party": party})
        if action == "buy":
            p["held"] += filled
            p["cost"] += filled * price
        else:
            qty = min(filled, p["held"])
            avg = p["cost"] / p["held"] if p["held"] else 0.0
            p["realized"] += qty * (price - avg)
            p["cost"] -= qty * avg
            p["held"] -= qty
    return out


def mm_owned(state_path: Path) -> set[str]:
    try:
        state = json.loads(state_path.read_text())
        return {str(k) for k in ((state.get("accounting") or {}).get("owned") or {})}
    except (FileNotFoundError, json.JSONDecodeError, ValueError):
        return set()


def arb_set_legs(rows: list[dict], markets: dict[str, dict], vb_held: dict[str, dict],
                 mm: set[str]) -> dict[str, dict]:
    """group -> {group_id, race, legs:[{exchange_id, party, qty, avg_cost}], sets}: complete NO sets
    made of the arbitrage engine's shares only (value-bet shares and market-maker races excluded).
    rows: account positions; markets: exchange -> {group_id, party, race}."""
    by_row = {str(r["exchangeId"]): r for r in rows}
    by_group: dict[str, list[str]] = {}
    for ex, meta in markets.items():
        by_group.setdefault(meta["group_id"], []).append(ex)
    out = {}
    for gid, exs in by_group.items():
        if len(exs) < 2 or any(ex in mm for ex in exs):
            continue
        legs = []
        for ex in exs:
            r = by_row.get(ex)
            qty = -int(round(float(r["quantity"]))) if r else 0
            cost = float(r["costBasis"]) if r else 0.0
            v = vb_held.get(ex)
            if v and v["side"] == "no" and v["held"] > 0:          # value-bet shares are not ours to sell
                qty -= v["held"]
                cost -= v["cost"]
            if qty <= 0:
                break
            legs.append({"exchange_id": ex, "party": markets[ex]["party"], "qty": qty,
                         "avg_cost": round(cost / qty, 5)})
        else:
            out[gid] = {"group_id": gid, "race": markets[exs[0]]["race"], "legs": legs,
                        "sets": min(l["qty"] for l in legs)}
    return out


def top_set_bid(group: dict, quotes: dict) -> float | None:
    """Sum of NO bids (= 1 - YES ask) at the top of book, from GET /exchanges/prices quotes."""
    total = 0.0
    for leg in group["legs"]:
        q = quotes.get(leg["exchange_id"])
        if q is None or q.ask is None:
            return None
        total += 1.0 - q.ask
    return total


def auto_plan(legs: list[dict], books: dict[str, ExchangeBook], sets_held: int, premium: float,
              depth_fraction: float, min_gain: float) -> tuple[dict | None, str]:
    """Sell only sets that beat holding: each sold set must fetch >= payout + premium (walking
    depth), take at most depth_fraction of what clears that price, and gain >= min_gain overall."""
    payout = len(legs) - 1
    floor_price = payout + premium
    full = plan(legs, books, sets_held, floor_price)
    k = int(math.floor(full["fill_sets"] * depth_fraction))
    if k < 1:
        return None, f"set bid {full['set_bid']} < {floor_price:.3f} (payout {payout} + {premium})"
    p = plan(legs, books, k, floor_price)
    gain = p["proceeds"] - p["fill_sets"] * payout
    if gain < min_gain:
        return None, f"gain over holding {gain:+.2f} < {min_gain}"
    return p, f"sell {p['fill_sets']} sets at avg {p['avg_set_price']} (payout {payout}): {gain:+.2f} over holding"


def record_unwind(db_path: Path, group_id: str, label: str, plan_: dict, result: dict, source: str) -> float:
    """Log an unwind as an arb trade: opportunity (kind 'unwind'), the sell orders + fills, and an
    outcome 'unwound' whose P&L is the gain over holding to settlement (holding was already counted
    as locked profit when the sets were bought). Returns that gain."""
    from .ledger import Ledger
    from .repair import LegFill
    sold = result.get("sold_sets", 0)
    # complete sets sold vs their payout; any extra shares a leg sold beyond complete sets vs their cost
    extra = sum((o.get("filled", 0) - sold) * o["avg_cost"] for o in result.get("orders", []))
    gain = round(result.get("proceeds", 0.0) - sold * plan_["payout_per_set"] - extra, 4)
    led = Ledger(db_path)
    try:
        now = time.time()
        cur = led.conn.execute(
            "INSERT INTO opportunities (signature, group_id, label, kind, first_seen, last_seen, sightings, "
            "available_qty, available_cost, available_profit, marginal_edge, sized_qty, sized_cost, sized_profit, "
            "legs_json, decision, reason) VALUES (?,?,?,?,?,?,1,?,?,?,?,?,?,?,?,?,?)",
            (f"{group_id}|unwind|{now}", group_id, label, "unwind", now, now, plan_["fill_sets"],
             plan_["proceeds"], plan_["pnl_vs_holding"], plan_.get("worst_set_price"), sold,
             result.get("proceeds", 0.0), gain, "[]", "execute", source))
        led.conn.commit()
        opp_id = int(cur.lastrowid)
        limits = {l["exchange_id"]: l["limit"] for l in plan_["legs"]}
        request = {"legs": [{"exchangeId": o["exchange_id"], "side": "no", "action": "sell",
                             "quantity": o["qty"], "price": limits.get(o["exchange_id"])}
                            for o in result.get("orders", [])]}
        response = [{"orderId": o.get("order_id"), "quantityTraded": o.get("filled", 0), "open": False}
                    for o in result.get("orders", [])]
        exec_id = led.record_execution(opp_id, "unwind", None, request, response,
                                       "ok" if result.get("ok") else "partial", result.get("message", ""))
        led.record_fills(exec_id, [LegFill(o["exchange_id"], "no", str(o.get("order_id")), o.get("filled", 0),
                                           round(o["proceeds"] / o["filled"], 5) if o.get("filled") else None)
                                   for o in result.get("orders", []) if o.get("order_id")])
        realized_vs_cost = sum(o.get("proceeds", 0.0) - o.get("filled", 0) * o["avg_cost"]
                               for o in result.get("orders", []) if o.get("filled"))
        if result.get("orders"):
            led.record_realized(group_id, source, realized_vs_cost,
                                f"sold {sold} sets of {label} for {result.get('proceeds', 0.0):,.2f}")
        status = "unwound" if result.get("ok") else ("unbalanced" if sold or result.get("orders") else "nothing_filled")
        led.record_outcome(opp_id, status, sold, gain,
                           f"{source}: sold {sold} sets for {result.get('proceeds', 0.0):,.2f}; "
                           f"{gain:+.2f} vs holding to settlement")
    finally:
        led.conn.close()
    return gain
