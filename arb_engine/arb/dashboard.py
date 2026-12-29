"""Local dashboard: python3 -m arb dashboard  ->  http://127.0.0.1:8765

Serves one page (dashboard.html) and one JSON endpoint (/api/state) that joins:
  - the engine ledger (data/arb.sqlite): every arb attempt, its orders and fills
  - live account data from the API: cash, open positions with marks, open orders
  - engine status: process alive, recent log lines

P&L definitions (all in SUSQies):
  realized    = cash + cost basis of open positions - initial balance
                (money actually banked: sold-back legs today, settled markets later)
  unrealized  = mark value of open positions - their cost basis   (what the site shows)
  guaranteed  = what open positions pay at settlement no matter who wins:
                per race, min(NO shares across legs) x (legs - 1)
  locked      = realized + guaranteed - cost basis   (the arb's true result)

API reads are cached (account 30 s, markets 30 min) so the dashboard barely touches
the per-key read budget the engine also uses.
"""
from __future__ import annotations

import json
import logging
import re
import secrets
import sqlite3
import subprocess
import threading
import time
from collections import defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .client import ApiError
from .config import Config
from .engine import resolve_tournament
from .books import fetch_exchange_book
from .groups import TITLE_RE, iter_pages, load_details_cache
from .executor import side_price_from_fill
from .squareoff import _record as record_arb_outcome
from .squareoff import record_manual_orders
from .ledger import own_realized
from .squareoff import execute_square_off, plan_square_off
from .overview import directional_legs, exit_preview, valid_price
from . import unwind
from .books import fetch_quotes

log = logging.getLogger(__name__)

PAGE = Path(__file__).with_name("dashboard.html")
MM_STATE = Path(__file__).resolve().parents[2] / "market_maker" / "data" / "mm_state.json"
MM_DB = MM_STATE.parent / "mm.sqlite"
VB_DIR = Path(__file__).resolve().parents[2] / "value_bet" / "data"
VB_STATE = VB_DIR / "vb_state.json"
VB_DB = VB_DIR / "vb.sqlite"
VB_KILL = VB_DIR.parent / "KILL"
MM_KILL = MM_STATE.parent.parent / "KILL"
NB_DIR = Path(__file__).resolve().parents[2] / "news_bet"
NB_STATE = NB_DIR / "data" / "nb_state.json"
NB_KILL = NB_DIR / "KILL"


def nb_high_impact(state: dict, hours: float = 24) -> list[dict]:
    """Stories the model flagged as high impact in the last `hours`."""
    out = []
    for st in state.get("stories") or []:
        try:
            d = json.loads(st.get("decision") or "{}")
        except (TypeError, ValueError):
            continue
        if d.get("_high") and time.time() - float(st.get("seen_ts") or 0) <= hours * 3600:
            out.append({"title": st["title"], "link": st.get("link"), "seen_ts": st["seen_ts"],
                        "impact": d.get("_impact"), "legs": d.get("_legs"), "outcome": st.get("outcome")})
    return out
CUP_DIR = Path(__file__).resolve().parents[2]


def _state_age(path: Path) -> tuple[dict, float | None]:
    try:
        st = json.loads(path.read_text())
        return st, round(time.time() - float(st.get("updated_at") or 0), 1)
    except (FileNotFoundError, json.JSONDecodeError, ValueError):
        return {}, None


def _log_age(path: Path) -> float | None:
    try:
        return round(time.time() - path.stat().st_mtime, 1)
    except OSError:
        return None


def vb_live_positions() -> dict[str, dict]:
    """Live value-bet holdings from its ledger: exchange -> {side, held, cost, realized, race, party}."""
    return unwind.vb_live_positions(VB_DB)

def proc_pids(cmd: str) -> list[str]:
    """PIDs running `cmd` (e.g. "python3 -u -m arb run --live") under any Python interpreter.
    The interpreter path varies (anaconda python3, Homebrew's framework Python, ...), so match
    "<something>python<version> <args>" to the end of the line; shells whose command line merely
    contains the text (followed by redirects etc.) don't match."""
    args = cmd.split(" ", 1)[1] if cmd.startswith("python") else cmd
    pattern = r"^[^ ]*[Pp]ython[0-9.]* " + re.escape(args) + "$"      # interpreter must be the command itself
    try:
        return subprocess.run(["pgrep", "-f", pattern], capture_output=True, text=True,
                              timeout=5).stdout.split()
    except (OSError, subprocess.SubprocessError):
        return []


def _proc_running(cmd: str) -> bool:
    return bool(proc_pids(cmd))
TRADE_STATUSES = ("filled", "repaired", "nothing_filled", "unbalanced", "unknown", "unwound",
                  "rejected", "flattened_manual")
LOG_NOISE = ("network error", "retry in")


class Cache:
    def __init__(self, ttl: float):
        self.ttl, self.at, self.value, self.lock = ttl, 0.0, None, threading.Lock()

    def get(self, loader):
        with self.lock:
            if self.value is None or time.time() - self.at > self.ttl:
                try:
                    self.value, self.at = loader(), time.time()
                except ApiError as exc:
                    log.warning("dashboard API read failed: %s", exc)
                    if self.value is None:
                        raise
            return self.value


class DashboardState:
    def __init__(self, cfg: Config, client):
        self.cfg = cfg
        self.client = client
        self.tournament = resolve_tournament(client, cfg.tournament_slug)
        self.account_cache = Cache(30)
        self.markets_cache = Cache(1800)
        self.token = secrets.token_urlsafe(24)   # required on every trading POST
        self.book_cache: dict = {}
        self.quotes_cache = Cache(20)
        self.watcher = unwind.Watcher(cfg.db_path.parent / "unwind_watches.json")
        self.trade_lock = threading.Lock()       # one square-off at a time

    # --- API --------------------------------------------------------------------------

    def _markets(self) -> dict[str, dict]:
        """exchange id -> {market_id, title, party, race, group_id}."""
        details = load_details_cache(self.cfg.details_cache)
        out = {}
        params = {"limit": 100, "tournamentId": self.tournament["id"], "status": "any"}
        for market in iter_pages(self.client, "/markets", params):
            mid = str(market["id"])
            info = (details.get(mid) or {}).get("details") or {}
            match = TITLE_RE.match(str(market.get("title") or ""))
            race = info.get("raceName") or (match.group("race") if match else market.get("title"))
            party = info.get("winnerName") or (match.group("party") if match else "?")
            group_id = (f"race:{info['raceId']}:{info.get('stageId') or '-'}" if info.get("raceId")
                        else f"title:{str(race).lower()}")
            for exchange in market.get("exchanges") or []:
                out[str(exchange["id"])] = {"market_id": mid, "title": market.get("title"),
                                            "party": party, "race": race, "group_id": group_id}
        return out

    def _account(self) -> dict:
        slug = self.tournament["slug"]
        tour = self.client.get(f"/tournaments/{slug}")
        positions = self.client.get(f"/tournaments/{slug}/portfolio/positions")
        orders = self.client.get("/orders", {"status": "open", "tournamentId": self.tournament["id"],
                                             "limit": 200})
        return {"tournament": tour, "positions": positions, "open_orders": orders.get("data") or []}

    # --- square off -------------------------------------------------------------------

    def square_off_preview(self, group_id: str) -> dict:
        markets = self.markets_cache.get(self._markets)
        tid = str(self.tournament["id"])
        legs = [e for e, m in markets.items() if m["group_id"] == group_id]
        positions = self.client.get(
            f"/tournaments/{self.tournament['slug']}/portfolio/positions").get("positions") or []
        books = {e: fetch_exchange_book(self.client, e, tid, 50) for e in legs}
        return plan_square_off(group_id, positions, markets, books)

    def square_off(self, group_id: str) -> dict:
        if not self.trade_lock.acquire(blocking=False):
            return {"ok": False, "message": "Another square-off is already running."}
        try:
            markets = self.markets_cache.get(self._markets)
            result = execute_square_off(self.client, self.tournament, group_id, markets,
                                        self.cfg.db_path)
        finally:
            self.trade_lock.release()
        self.account_cache.at = 0.0   # force fresh positions on the next refresh
        return result

    # --- ledger -------------------------------------------------------------------------

    def _ledger(self) -> tuple[list[dict], list[dict], list[dict], dict[int, list[dict]]]:
        path = self.cfg.db_path
        if not path.exists():
            return [], [], [], {}
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            opps = [dict(r) for r in conn.execute("SELECT * FROM opportunities")]
            outcomes = [dict(r) for r in conn.execute("SELECT * FROM outcomes ORDER BY ts")]
            executions = [dict(r) for r in conn.execute("SELECT * FROM executions ORDER BY id")]
            fills: dict[int, list[dict]] = defaultdict(list)
            for row in conn.execute("SELECT * FROM fills"):
                fills[row["execution_id"]].append(dict(row))
        finally:
            conn.close()
        return opps, outcomes, executions, fills

    # --- assembly -----------------------------------------------------------------------

    def build(self) -> dict[str, Any]:
        markets = self.markets_cache.get(self._markets)
        account = self.account_cache.get(self._account)
        opps, outcomes, executions, fills = self._ledger()

        trades = self._trades(opps, outcomes, executions, fills, markets)
        rows = account["positions"].get("positions") or []
        summary = account["positions"].get("summary") or {}
        tour = account["tournament"]

        # One account, two strategies. The market maker rebuilds its own positions and cash from
        # the exchange's fills; everything else is the arbitrage book.
        mm = self._mm_accounting()
        owned = mm["owned"]

        def is_mm(row) -> bool:
            # By leg, not exact size: the market maker never trades races that hold arbitrage
            # positions, and its live share count can lag the account until its next rebuild.
            return str(row["exchangeId"]) in owned
        arb_rows = [r for r in rows if not is_mm(r)]
        mm_rows = [r for r in rows if is_mm(r)]
        positions = self._positions(arb_rows, markets)

        cash = float(tour.get("myBalance") or 0)
        initial = float(tour.get("initialBalance") or 0)
        cost = float(summary.get("totalCostBasis") or 0)
        mark = float(summary.get("totalMarketValue") or 0)
        cash_arb = cash - mm["platform_cash"]
        cost_arb = sum(float(r["costBasis"]) for r in arb_rows)
        mark_arb = sum(float(r["marketValue"]) for r in arb_rows)
        mark_mm = sum(float(r["marketValue"]) for r in mm_rows)
        guaranteed = sum(p["guaranteed"] for p in positions)
        realized = cash_arb + cost_arb - initial
        counts = {status: 0 for status in TRADE_STATUSES}
        for trade in trades:
            counts[trade["status"]] = counts.get(trade["status"], 0) + 1

        cumulative, running = [], 0.0
        for trade in sorted((t for t in trades if t["pnl"] is not None), key=lambda t: t["ts"]):
            running += trade["pnl"]
            cumulative.append({"ts": trade["ts"], "race": trade["race"], "pnl": trade["pnl"],
                               "cum": round(running, 4), "status": trade["status"]})

        locked = cash_arb + guaranteed - initial          # = realized + guaranteed - cost of arb positions
        # Value bets live in the same non-MM pool: take them out of the arbitrage numbers.
        vb = self._vb_view(rows)
        realized -= vb["realized"]
        # The account residual above books sells oldest-shares-first across strategies; the arb
        # engine's own realized comes from its ledger, and the gap is shown as allocation.
        own = own_realized(self.cfg.db_path)
        allocation = realized - own["total"]
        locked += vb["cost"] - vb["realized"]
        unrealized_arb = (mark_arb - cost_arb) - (vb["value"] - vb["cost"])
        site_pnl = cash + mark - initial
        reconciliation = {
            "site_pnl": round(site_pnl, 4),
            "arb_at_site_prices": round(cash_arb + mark_arb - initial - vb["at_site"], 4),
            "arb_allocation": round(allocation, 4),
            "vb_at_site_prices": round(vb["at_site"], 4),
            "mm_at_site_prices": round(mm["platform_cash"] + mark_mm, 4),
            "mm_at_mid": mm["pnl_mid"],
            "mm_positions": len(mm_rows),
            "mm_available": mm["available"],
            "mm_rebuilt_at": mm["rebuilt_at"],
        }
        return {
            "generated_at": time.time(),
            "tournament": {"name": tour.get("name"), "slug": tour.get("slug"),
                           "endDate": tour.get("endDate"), "currency": tour.get("currencyName")},
            "engine": self._engine(),
            "account": {
                "cash": cash, "initial": initial, "cost_basis": round(cost_arb - vb["cost"], 4), "mark_value": mark,
                "account_value": cash + mark, "realized": own["total"], "realized_parts": own,
                "realized_account_basis": round(realized, 4), "allocation": round(allocation, 4),
                "unrealized": round(unrealized_arb, 4), "guaranteed": guaranteed,
                "locked": round(locked, 4), "open_orders": len(account["open_orders"]),
                "ledger_pnl": round(running, 4),
            },
            "reconciliation": reconciliation,
            "counts": counts,
            "trades": trades,
            "positions": positions,
            "cumulative": cumulative,
            "config": {"min_edge": self.cfg.min_edge, "max_sets": self.cfg.max_sets,
                       "max_fraction": self.cfg.max_fraction,
                       "repair_loss_cap_trade": self.cfg.repair_loss_cap_trade},
        }

    # --- combined overview -----------------------------------------------------------

    def _vb_view(self, rows: list[dict]) -> dict:
        """Value-bet holdings valued at the site's marks (per-share mark = marketValue / |qty|)."""
        held = vb_live_positions()
        marks = {str(r["exchangeId"]): (float(r["marketValue"]) / abs(float(r["quantity"])))
                 for r in rows if float(r["quantity"])}
        cost = sum(p["cost"] for p in held.values())
        value = sum(p["held"] * marks.get(ex, 0.0) for ex, p in held.items())
        realized = sum(p["realized"] for p in held.values())
        return {"positions": held, "cost": round(cost, 4), "value": round(value, 4),
                "realized": round(realized, 4), "unrealized": round(value - cost, 4),
                "at_site": round(value - cost + realized, 4)}

    def _book(self, exchange_id: str, max_age: float = 90.0):
        cached = self.book_cache.get(exchange_id)
        if cached and time.time() - cached[0] < max_age:
            return cached[1]
        book = fetch_exchange_book(self.client, exchange_id, str(self.tournament["id"]), 50)
        self.book_cache[exchange_id] = (time.time(), book)
        return book

    def _mm_state(self) -> dict:
        try:
            return json.loads(MM_STATE.read_text())
        except (FileNotFoundError, json.JSONDecodeError, ValueError):
            return {}

    def overview(self) -> dict:
        arb = self.build()
        mm = self._mm_state()
        acc = mm.get("accounting") or {}
        owned = {str(k) for k in (acc.get("owned") or {})}
        account = self.account_cache.get(self._account)
        markets = self.markets_cache.get(self._markets)
        positions = account["positions"].get("positions") or []
        dirs = directional_legs(positions, markets, owned)
        vb_held = vb_live_positions()
        for leg in dirs:
            if leg["exchange_id"] in vb_held and vb_held[leg["exchange_id"]]["held"] > 0:
                leg["strategy"] = "value bet" if leg["strategy"] != "market maker" else leg["strategy"]
        for leg in dirs:
            try:
                leg["exit"] = exit_preview(self._book(leg["exchange_id"]), leg["side"], leg["qty"], leg["avg_cost"])
            except ApiError as exc:
                leg["exit"] = {"error": str(exc)}
        summary = account["positions"].get("summary") or {}
        tour = account["tournament"]
        cash = float(tour.get("myBalance") or 0)
        initial = float(tour.get("initialBalance") or 0)
        cost_all = float(summary.get("totalCostBasis") or 0)
        mark_all = float(summary.get("totalMarketValue") or 0)
        a, r = arb["account"], arb["reconciliation"]
        site_view = self.mm_site_view({k: 1 for k in owned}) if owned else {}
        orders = []
        for o in account["open_orders"]:
            meta = markets.get(str(o.get("exchangeId")), {})
            orders.append({"id": o.get("id"), "exchange_id": str(o.get("exchangeId")), "race": meta.get("race"),
                           "party": meta.get("party"), "side": o.get("side"), "action": o.get("action"),
                           "qty": o.get("quantity"), "price": o.get("priceLimit"),
                           "expires": o.get("expirationDate"), "created": o.get("createdAt")})
        squared = sum((l.get("exit") or {}).get("pnl_now", 0.0) for l in dirs)
        return {
            "generated_at": time.time(),
            "tournament": arb["tournament"],
            "engines": {"arb_running": arb["engine"]["running"], "arb_kill_file": arb["engine"]["kill_file"],
                        "mm_running": _proc_running("python3 -u -m mm run --live"),
                        "mm_status": mm.get("status"), "mm_mode": mm.get("mode"),
                        "mm_model": (mm.get("config") or {}).get("quote_model")},
            "account": {
                "cash": cash, "account_value": round(cash + mark_all, 4), "initial": initial,
                "total_pnl": round(cash + mark_all - initial, 4),
                "site_unrealized": round(mark_all - cost_all, 4),
                "realized_all": round(cash + cost_all - initial, 4),
                "open_orders": len(orders),
            },
            "arb": {"locked": a["locked"], "realized": a["realized"], "unrealized": a["unrealized"],
                    "allocation": a["allocation"],
                    "guaranteed": a["guaranteed"], "capital": a["cost_basis"],
                    "at_site": r["arb_at_site_prices"],
                    "sets": sum(1 for p in arb["positions"] if p["balanced"]),
                    "one_sided": sum(1 for p in arb["positions"] if not p["balanced"]),
                    "trades": len(arb["trades"]), "ledger_pnl": a.get("ledger_pnl")},
            "vb": self._vb_summary(positions, r),
            "mm": {"total_mid": (mm.get("pnl") or {}).get("total"), "realized": acc.get("realized"),
                   "unrealized_mid": acc.get("unrealized"), "unrealized_site": site_view.get("unrealized"),
                   "at_site": r["mm_at_site_prices"], "fills": acc.get("rebuilt_fills"),
                   "positions": len(owned), "rebuilt_at": acc.get("rebuilt_at")},
            "directional": {
                "legs": dirs, "count": len(dirs),
                "cost": round(sum(l["cost"] for l in dirs), 4), "value": round(sum(l["value"] for l in dirs), 4),
                "unrealized": round(sum(l["unrealized"] for l in dirs), 4),
                "pnl_if_squared_now": round(squared, 4),
            },
            "open_orders": orders,
        }

    # --- arbitrage sets: unwind to free capital -----------------------------------------

    def _unwound(self) -> list[str]:
        try:
            return json.loads(self.cfg.unwound_file.read_text())
        except (FileNotFoundError, ValueError):
            return []

    def set_unwound(self, group_id: str, blocked: bool) -> None:
        groups = set(self._unwound())
        (groups.add if blocked else groups.discard)(group_id)
        self.cfg.unwound_file.write_text(json.dumps(sorted(groups)))

    def _set_legs(self) -> dict[str, dict]:
        """group -> {race, legs:[{exchange_id, party, qty, avg_cost}], sets} from arbitrage-only NO shares."""
        account = self.account_cache.get(self._account)
        markets = self.markets_cache.get(self._markets)
        return unwind.arb_set_legs(account["positions"].get("positions") or [], markets,
                                   vb_live_positions(), set(self._mm_accounting()["owned"]))

    def arb_sets(self) -> dict:
        groups = self._set_legs()
        tid = str(self.tournament["id"])
        quotes = self.quotes_cache.get(lambda: fetch_quotes(
            self.client, [l["exchange_id"] for g in groups.values() for l in g["legs"]], tid))
        unwound, watches = set(self._unwound()), {w["group_id"]: w for w in self.watcher.list()}
        rows, tot = [], defaultdict(float)
        for g in groups.values():
            n, sets = len(g["legs"]), g["sets"]
            cost = sum(l["avg_cost"] for l in g["legs"])
            no_bids = [(1 - quotes[l["exchange_id"]].ask) if quotes.get(l["exchange_id"]) and quotes[l["exchange_id"]].ask is not None
                       else None for l in g["legs"]]
            no_asks = [(1 - quotes[l["exchange_id"]].bid) if quotes.get(l["exchange_id"]) and quotes[l["exchange_id"]].bid is not None
                       else None for l in g["legs"]]
            set_bid = round(sum(no_bids), 5) if None not in no_bids else None
            set_ask = round(sum(no_asks), 5) if None not in no_asks else None
            row = {**g, "n_legs": n, "cost_per_set": round(cost, 5), "payout_per_set": n - 1,
                   "capital": round(sets * cost, 4), "locked": round(sets * (n - 1 - cost), 4),
                   "return_pct": round(100 * (n - 1 - cost) / cost, 3) if cost else None,
                   "set_bid": set_bid, "set_ask": set_ask,
                   "pnl_at_bid": round(sets * (set_bid - cost), 4) if set_bid is not None else None,
                   "pnl_at_mid": round(sets * ((set_bid + set_ask) / 2 - cost), 4) if set_bid is not None and set_ask is not None else None,
                   "gap": round(cost - set_bid, 5) if set_bid is not None else None,
                   "leg_quotes": [{"party": l["party"], "no_bid": b, "no_ask": a} for l, b, a in zip(g["legs"], no_bids, no_asks)],
                   "blocked": g["group_id"] in unwound, "watch": watches.get(g["group_id"])}
            rows.append(row)
            for k in ("capital", "locked"):
                tot[k] += row[k]
            tot["sets"] += sets
            if row["pnl_at_bid"] is not None:
                tot["pnl_at_bid"] += row["pnl_at_bid"]
            if row["pnl_at_mid"] is not None:
                tot["pnl_at_mid"] += row["pnl_at_mid"]
            if row["gap"] is not None and row["gap"] <= 0:
                tot["capital_free_at_breakeven"] += row["capital"]
        rows.sort(key=lambda r: (r["gap"] if r["gap"] is not None else 9))
        return {"generated_at": time.time(), "races": rows, "totals": {k: round(v, 4) for k, v in tot.items()},
                "watches": self.watcher.list(), "engine_paused": self.cfg.kill_file.exists()}

    def unwind_plan(self, group_id: str, sets: int | None, min_price: float | None) -> dict:
        g = self._set_legs().get(group_id)
        if not g:
            return {"ok": False, "message": "No complete arbitrage sets in that race."}
        tid = str(self.tournament["id"])
        books = {l["exchange_id"]: fetch_exchange_book(self.client, l["exchange_id"], tid, 100) for l in g["legs"]}
        k = max(1, min(sets or g["sets"], g["sets"]))
        out = unwind.plan(g["legs"], books, k, min_price)
        out.update(ok=True, group_id=group_id, race=g["race"], sets_available=g["sets"],
                   at_breakeven=unwind.plan(g["legs"], books, g["sets"], out["cost_per_set"]))
        return out

    def unwind_now(self, group_id: str, sets: int, min_price: float | None) -> dict:
        if not self.trade_lock.acquire(blocking=False):
            return {"ok": False, "message": "Another trade is in progress."}
        try:
            self.account_cache.at = 0.0
            p = self.unwind_plan(group_id, sets, min_price)
            if not p.get("ok"):
                return p
            self.set_unwound(group_id, True)       # arb engine must not buy it back
            result = unwind.execute(self.client, str(self.tournament["id"]), p)
            if result.get("orders"):
                record_manual_orders(self.cfg.db_path, [o.get("order_id") for o in result["orders"]])
                try:        # the orders are already sent: a ledger problem must not report the sale as failed
                    gain = unwind.record_unwind(self.cfg.db_path, group_id, p["race"], p, result, "dashboard unwind")
                except sqlite3.Error as exc:
                    log.error("unwind of %s EXECUTED but not recorded (%s): %s", p["race"], exc,
                              json.dumps({"plan": p, "result": result}, default=str))
                    result["message"] = f"{result.get('message', '')} Recording in the ledger failed ({exc}); see dashboard.log."
                    gain = 0.0
                result["gain_vs_holding"] = gain
                log.info("dashboard unwind: sold %s sets of %s for %.2f (P&L vs cost %+.2f, vs holding %+.2f)",
                         result["sold_sets"], p["race"], result["proceeds"], result["pnl"], gain)
            return {**result, "race": p["race"]}
        finally:
            self.account_cache.at = 0.0
            self.trade_lock.release()

    def watch_check(self, w: dict) -> dict:
        """One look at a watched race: sell whatever whole sets clear the target price."""
        self.account_cache.at = 0.0
        p = self.unwind_plan(w["group_id"], w["remaining"], w["target"])
        if not p.get("ok"):
            return {"remaining": 0, "status": "done", "note": p.get("message")}
        update = {"last_set_price": p["set_bid"], "remaining": min(w["remaining"], p["sets_available"])}
        if p["fill_sets"] < min(10, update["remaining"]):
            return update                               # not enough sets at the target yet
        result = self.unwind_now(w["group_id"], p["fill_sets"], w["target"])
        sold = result.get("sold_sets", 0)
        update.update(remaining=update["remaining"] - sold, sold=w["sold"] + sold,
                      proceeds=round(w["proceeds"] + result.get("proceeds", 0.0), 4),
                      pnl=round(w["pnl"] + result.get("pnl", 0.0), 4), note=result.get("message"))
        return update

    def _vb_summary(self, positions: list[dict], recon: dict) -> dict:
        view = self._vb_view(positions)
        try:
            st = json.loads(VB_STATE.read_text())
        except (FileNotFoundError, json.JSONDecodeError, ValueError):
            st = {}
        return {"running": _proc_running("python3 -u -m vb run --live") or _proc_running("python3 -u -m vb run"),
                "paused": VB_KILL.exists(),
                "mode": st.get("mode"), "age_s": round(time.time() - st["updated_at"], 1) if st.get("updated_at") else None,
                "at_site": recon.get("vb_at_site_prices"), "realized": view["realized"],
                "unrealized": view["unrealized"], "cost": view["cost"],
                "positions": sum(1 for p in view["positions"].values() if p["held"] > 0),
                "shadow_pnl": st.get("pnl") if st.get("mode") == "shadow" else None,
                "expected_at_fair": (st.get("pnl") or {}).get("expected_at_fair")}

    def preview(self, exchange_id: str, side: str, qty: int, limit: float | None,
                avg_cost: float | None = None) -> dict:
        account = self.account_cache.get(self._account)
        markets = self.markets_cache.get(self._markets)
        owned = {str(k) for k in ((self._mm_state().get("accounting") or {}).get("owned") or {})}
        legs = directional_legs(account["positions"].get("positions") or [], markets, owned)
        leg = next((l for l in legs if l["exchange_id"] == exchange_id and l["side"] == side), None)
        if leg is None:
            return {"ok": False, "message": "No directional position on that leg."}
        qty = max(1, min(qty, leg["qty"]))
        book = self._book(exchange_id, max_age=0)
        cost = avg_cost if avg_cost is not None else leg["avg_cost"]
        return {"ok": True, "leg": leg, **exit_preview(book, side, qty, cost, limit)}

    def trade(self, body: dict) -> dict:
        """Sell directional shares from the dashboard: mode "now" (fill what's there, cancel the
        rest) or "rest" (leave the remainder as a limit order). Only directional shares, never
        more than the directional quantity, so hedged arbitrage sets cannot be broken."""
        ex, side = str(body.get("exchange_id") or ""), str(body.get("side") or "")
        mode = str(body.get("mode") or "now")
        try:
            qty, price = int(body.get("qty")), round(float(body.get("price")), 3)
        except (TypeError, ValueError):
            return {"ok": False, "message": "qty and price are required."}
        if side not in ("yes", "no") or mode not in ("now", "rest") or qty <= 0 or not valid_price(price):
            return {"ok": False, "message": "Invalid order: price must be on the 0.005 grid within 0.005-0.995."}
        if not self.trade_lock.acquire(blocking=False):
            return {"ok": False, "message": "Another trade is in progress."}
        try:
            self.account_cache.at = 0.0
            account = self.account_cache.get(self._account)
            markets = self.markets_cache.get(self._markets)
            owned = {str(k) for k in ((self._mm_state().get("accounting") or {}).get("owned") or {})}
            legs = directional_legs(account["positions"].get("positions") or [], markets, owned)
            leg = next((l for l in legs if l["exchange_id"] == ex and l["side"] == side), None)
            if leg is None:
                return {"ok": False, "message": "That leg has no directional shares (it may be fully hedged)."}
            if qty > leg["qty"]:
                return {"ok": False, "message": f"Only {leg['qty']} directional shares on that leg."}
            tid = str(self.tournament["id"])
            resp = self.client.post("/orders", {
                "idempotencyKey": f"dash-{secrets.token_hex(8)}", "exchangeId": ex, "side": side,
                "action": "sell", "quantity": qty, "price": price, "tournamentId": tid})
            oid = str(resp.get("orderId"))
            filled = int(round(abs(float(resp.get("quantityTraded") or 0))))
            proceeds = abs(float(resp.get("totalCost") or 0))
            resting = qty - filled
            if resp.get("open") and mode == "now":
                try:
                    self.client.delete(f"/orders/{oid}")
                except ApiError as exc:
                    log.warning("cancel of %s failed: %s", oid, exc)
                report = self.client.get(f"/orders/{oid}/fills", {"limit": 1})
                filled = int(round(abs(float(report.get("totalQuantityFilled") or 0))))
                proceeds = filled * side_price_from_fill(side, report.get("avgFillPrice"), price)
                resting = 0
            detail = f"dashboard sell {filled}/{qty} {side.upper()} @ {price} ({mode}); order {oid}"
            avg_px = proceeds / filled if filled else price
            vb = vb_live_positions().get(ex)
            vb_qty = min(qty, vb["held"]) if vb and vb["side"] == side and vb["held"] > 0 else 0
            vb_filled = min(filled, vb_qty)
            pnl_vb = vb_filled * (avg_px - vb["cost"] / vb["held"]) if vb_qty else 0.0
            pnl_other = (filled - vb_filled) * (avg_px - leg["avg_cost"])
            pnl = round(pnl_vb + pnl_other, 4)
            if vb_qty:
                self._record_vb_sell(oid, ex, vb, side, vb_qty, vb_filled, avg_px, price,
                                     still_open=(mode == "rest" and resting > 0),
                                     block=bool(body.get("block_vb", True)))
            if ex in owned:
                self._record_mm_order(oid, ex, side, price, qty)
            else:
                record_manual_orders(self.cfg.db_path, [oid])
            if ex not in owned and filled > vb_filled:
                record_arb_outcome(self.cfg.db_path, leg["group_id"], round(pnl_other, 4), detail)
            log.info("dashboard trade: %s on %s -> %s", detail, ex, pnl)
            return {"ok": True, "order_id": oid, "filled": filled, "resting": resting if mode == "rest" else 0,
                    "proceeds": round(proceeds, 4), "pnl": pnl,
                    "message": f"Sold {filled} of {qty}" + (f"; {resting} resting at {price}" if mode == "rest" and resting else "")}
        except ApiError as exc:
            return {"ok": False, "message": f"Order failed: {exc}"}
        finally:
            self.account_cache.at = 0.0
            self.book_cache.pop(ex, None)
            self.trade_lock.release()

    def _record_vb_sell(self, oid: str, ex: str, vb: dict, side: str, qty: int, filled: int,
                        avg_px: float, limit: float, still_open: bool, block: bool) -> None:
        """Keep the value bettor's books right after a manual sale, and (optionally) stop it re-buying."""
        try:
            conn = sqlite3.connect(str(VB_DB), timeout=10)
            conn.execute("CREATE TABLE IF NOT EXISTS blocks (exchange_id TEXT PRIMARY KEY, ts REAL, reason TEXT)")
            now = time.time()
            conn.execute(
                "INSERT OR REPLACE INTO orders (order_id, ts, mode, exchange_id, race, party, side, action, qty,"
                " limit_price, fair, edge, status, filled, avg_price, closed_ts)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (oid, now, "live", ex, vb.get("race"), vb.get("party"), side, "sell", qty, limit, None, None,
                 "open" if still_open else "closed", filled, round(avg_px, 5) if filled else None,
                 None if still_open else now))
            if block:
                conn.execute("INSERT OR REPLACE INTO blocks (exchange_id, ts, reason) VALUES (?,?,?)",
                             (ex, now, "squared off by hand from the dashboard"))
            conn.execute("INSERT INTO events (ts, kind, detail) VALUES (?,?,?)",
                         (now, "manual_exit", f"dashboard sell {filled}/{qty} {side.upper()} {vb.get('race')} / "
                                              f"{vb.get('party')} @ {round(avg_px, 4)}" + (" · re-buying blocked" if block else "")))
            conn.commit()
            conn.close()
        except sqlite3.Error as exc:
            log.warning("could not record value-bet sale: %s", exc)

    def vb_unblock(self, exchange_id: str) -> None:
        conn = sqlite3.connect(str(VB_DB), timeout=10)
        conn.execute("CREATE TABLE IF NOT EXISTS blocks (exchange_id TEXT PRIMARY KEY, ts REAL, reason TEXT)")
        conn.execute("DELETE FROM blocks WHERE exchange_id=?", (exchange_id,))
        conn.commit()
        conn.close()

    def _record_mm_order(self, oid: str, ex: str, side: str, price: float, qty: int) -> None:
        """Keep the market maker's books consistent: register the order as its own."""
        try:
            conn = sqlite3.connect(str(MM_DB), timeout=10)
            kind = "ask" if side == "yes" else "bid"          # selling YES removes YES; selling NO adds it
            yes_price = price if side == "yes" else round(1 - price, 3)
            conn.execute("INSERT OR IGNORE INTO orders (order_id, ts, exchange_id, kind, price, qty) "
                         "VALUES (?,?,?,?,?,?)", (oid, time.time(), ex, kind, yes_price, qty))
            conn.execute("INSERT OR REPLACE INTO order_kinds (order_id, kind, action, side) VALUES (?,?,?,?)",
                         (oid, kind, "sell", side))
            conn.commit()
            conn.close()
        except sqlite3.Error as exc:
            log.warning("could not record MM order: %s", exc)

    def cancel_order(self, order_id: str) -> dict:
        try:
            self.client.delete(f"/orders/{order_id}")
            self.account_cache.at = 0.0
            return {"ok": True, "message": f"Cancelled order {order_id}."}
        except ApiError as exc:
            return {"ok": False, "message": f"Cancel failed: {exc}"}

    def mm_site_view(self, owned: dict) -> dict:
        """The market maker's open inventory valued the way the site values it."""
        try:
            account = self.account_cache.get(self._account)
        except ApiError:
            return {}
        rows = [r for r in (account["positions"].get("positions") or []) if str(r["exchangeId"]) in owned]
        cost = sum(float(r["costBasis"]) for r in rows)
        value = sum(float(r["marketValue"]) for r in rows)
        return {"positions": len(rows), "cost": round(cost, 4), "value": round(value, 4),
                "unrealized": round(value - cost, 4)}

    def _mm_accounting(self) -> dict:
        """The market maker's own positions and cash (rebuilt from exchange fills), from its state file."""
        empty = {"owned": {}, "platform_cash": 0.0, "pnl_mid": None, "available": False, "rebuilt_at": None}
        try:
            state = json.loads(MM_STATE.read_text())
        except (FileNotFoundError, json.JSONDecodeError, ValueError):
            return empty
        acc = state.get("accounting") or {}
        if not acc:
            return empty
        return {"owned": {str(k): int(v) for k, v in (acc.get("owned") or {}).items()},
                "platform_cash": float(acc.get("platform_cash") or 0.0),
                "pnl_mid": (state.get("pnl") or {}).get("total"),
                "available": True, "rebuilt_at": acc.get("rebuilt_at")}

    def _trades(self, opps, outcomes, executions, fills, markets) -> list[dict]:
        by_opp: dict[int, list[dict]] = defaultdict(list)
        for outcome in outcomes:
            by_opp[outcome["opportunity_id"]].append(outcome)
        exec_by_opp: dict[int, list[dict]] = defaultdict(list)
        for execution in executions:
            exec_by_opp[execution["opportunity_id"]].append(execution)
        opp_by_id = {o["id"]: o for o in opps}

        trades = []
        for opp_id, outs in by_opp.items():
            opp = opp_by_id.get(opp_id, {})
            final = outs[-1]
            pnls = [o["expected_pnl"] for o in outs if o["expected_pnl"] is not None]
            orders, net_cost = [], 0.0
            for execution in exec_by_opp.get(opp_id, []):
                request = json.loads(execution["request_json"] or "null") or {}
                response = json.loads(execution["response_json"] or "null") or []
                fill_by_exchange = {f["exchange_id"]: f for f in fills.get(execution["id"], [])}
                for i, leg in enumerate(request.get("legs") or []):
                    eid = str(leg["exchangeId"])
                    resp = response[i] if isinstance(response, list) and i < len(response) else {}
                    fill = fill_by_exchange.get(eid, {})
                    filled = fill.get("filled", resp.get("quantityTraded", 0)) or 0
                    avg = fill.get("avg_price")
                    value = filled * avg if avg is not None else 0.0
                    net_cost += value if leg["action"] == "buy" else -value
                    meta = markets.get(eid, {})
                    orders.append({
                        "phase": execution["phase"], "ts": execution["ts"],
                        "exchange_id": eid, "party": meta.get("party", "?"),
                        "side": leg["side"], "action": leg["action"], "qty": leg["quantity"],
                        "limit": leg["price"], "filled": filled, "avg_price": avg,
                        "order_id": resp.get("orderId"), "rested": bool(resp.get("open")),
                    })
            status = final["status"]
            trades.append({
                "id": opp_id, "ts": outs[0]["ts"], "race": opp.get("label") or "?",
                "group_id": opp.get("group_id"), "kind": opp.get("kind"), "status": status,
                "sets": final["sets"], "cost": round(net_cost, 4),
                "pnl": round(sum(pnls), 4) if pnls else None,
                "planned_sets": opp.get("sized_qty"), "planned_profit": opp.get("sized_profit"),
                "available_sets": opp.get("available_qty"),
                "available_profit": opp.get("available_profit"),
                "detail": " | ".join(o["detail"] for o in outs if o["detail"]),
                "orders": orders,
            })
        trades.sort(key=lambda t: t["ts"], reverse=True)
        return trades

    def _positions(self, rows: list[dict], markets: dict) -> list[dict]:
        races: dict[str, list[dict]] = defaultdict(list)
        for row in rows:
            meta = markets.get(str(row["exchangeId"]), {})
            key = str(meta.get("group_id") or row.get("marketTitle"))
            races[key].append({**row, "party": meta.get("party", "?"),
                               "race": meta.get("race") or row.get("marketTitle")})
        # Legs we hold nothing on still count: a race needs every party's NO to be a set.
        legs_per_group: dict[str, int] = defaultdict(int)
        for meta in markets.values():
            legs_per_group[meta["group_id"]] += 1

        out = []
        for key, legs in races.items():
            n_legs = max(legs_per_group.get(key, len(legs)), len(legs))
            no_qty = [max(0.0, -float(leg["quantity"])) for leg in legs]
            yes_qty = [max(0.0, float(leg["quantity"])) for leg in legs]
            sets = min(no_qty) if len(legs) == n_legs else 0.0
            cost = sum(float(leg["costBasis"]) for leg in legs)
            mark = sum(float(leg["marketValue"]) for leg in legs)
            # Guaranteed payout: complete NO sets pay (n-1) each; extra shares are not guaranteed.
            guaranteed = sets * (n_legs - 1)
            balanced = len(legs) == n_legs and len(set(no_qty)) == 1 and not any(yes_qty)
            out.append({
                "race": legs[0]["race"], "group_id": key, "legs": [
                    {"party": leg["party"], "exchange_id": str(leg["exchangeId"]),
                     "qty": float(leg["quantity"]), "avg_cost": float(leg["avgCost"]),
                     "cost": float(leg["costBasis"]), "mark": float(leg["marketValue"]),
                     "price": leg.get("currentPrice")} for leg in legs],
                "n_legs": n_legs, "sets": sets, "cost": round(cost, 4), "mark": round(mark, 4),
                "unrealized": round(mark - cost, 4), "guaranteed": guaranteed,
                "locked": round(guaranteed - cost, 4), "balanced": balanced,
            })
        out.sort(key=lambda p: p["race"])
        return out

    def engines(self) -> dict:
        """Status of every strategy process, for the bar at the top of each tab (no API calls)."""
        arb_live = _proc_running("python3 -u -m arb run --live") or _proc_running("python3 -u -m arb run --live --unwind-only")
        vb_live = _proc_running("python3 -u -m vb run --live")
        vb_any = vb_live or _proc_running("python3 -u -m vb run")
        mm_live = _proc_running("python3 -u -m mm run --live")
        mm_any = mm_live or _proc_running("python3 -u -m mm run")
        vb_st, vb_age = _state_age(VB_STATE)
        mm_st, mm_age = _state_age(MM_STATE)
        nb_st, nb_age = _state_age(NB_STATE)
        nb_live = _proc_running("python3 -u -m nb run --live")
        nb_any = nb_live or _proc_running("python3 -u -m nb run")
        nb_flags = nb_high_impact(nb_st) if nb_st else []
        arb_age = _log_age(self.cfg.db_path.parent / "engine.log")
        watches = [w for w in self.watcher.list() if w.get("status") == "watching"]
        return {
            "arb": {"label": "Arb engine", "running": arb_live, "paused": self.cfg.kill_file.exists(),
                    "mode": "live" if arb_live else None, "age_s": arb_age, "can_pause": True,
                    "detail": f"unwind watcher: {len(watches)} race(s) watching",
                    "start": "cd predictions-cup/arb_engine && nohup caffeinate -i python3 -u -m arb run --live >> data/engine.log 2>&1 &"},
            "vb": {"label": "Value bets", "running": vb_any, "paused": VB_KILL.exists(),
                   "mode": "live" if vb_live else ("shadow" if vb_any else None), "age_s": vb_age, "can_pause": True,
                   "detail": (f"{len(vb_st.get('positions') or [])} positions · cycle {vb_st.get('cycles')}"
                              + (f" · error: {vb_st['last_error']}" if vb_st.get("last_error") else "")) if vb_st else "",
                   "start": "cd predictions-cup/value_bet && nohup caffeinate -i python3 -u -m vb run --live >> data/vb.log 2>&1 &"},
            "nb": {"label": "News bets", "running": nb_any, "paused": NB_KILL.exists(),
                   "mode": "live" if nb_live else ("shadow" if nb_any else None), "age_s": nb_age, "can_pause": True,
                   "detail": (f"{(nb_st.get('stats') or {}).get('analyzed', 0)} stories analysed · "
                              f"{len(nb_st.get('positions') or [])} positions"
                              + (f" · ⚑ {len(nb_flags)} HIGH-IMPACT story(ies) in 24 h" if nb_flags else "")) if nb_st else "",
                   "high_impact": len(nb_flags),
                   "start": "cd predictions-cup/news_bet && nohup caffeinate -i python3 -u -m nb run --live >> data/nb.log 2>&1 &"},
            "mm": {"label": "Market maker", "running": mm_any, "paused": MM_KILL.exists(),
                   "mode": "live" if mm_live else ("shadow" if mm_any else None), "age_s": mm_age, "can_pause": False,
                   "detail": (f"status {mm_st.get('status')}" + (f" · stopped: {mm_st['stop_reason']}" if mm_st.get("stop_reason") else ""))
                             if mm_st else "",
                   "start": "cd predictions-cup/market_maker && nohup caffeinate -i python3 -u -m mm run --live >> data/mm.out 2>&1 &"},
        }

    def engine_control(self, engine: str, action: str) -> dict:
        kill = {"arb": self.cfg.kill_file, "vb": VB_KILL, "mm": MM_KILL, "nb": NB_KILL}.get(engine)
        if kill is None or action not in ("pause", "resume"):
            return {"ok": False, "message": "Unknown engine or action."}
        if action == "pause":
            kill.write_text("paused from the dashboard\n")
        else:
            kill.unlink(missing_ok=True)
        log.info("dashboard: %s %s", action, engine)
        return {"ok": True, "paused": kill.exists()}

    def _engine(self) -> dict:
        try:
            pids = proc_pids("python3 -u -m arb run --live") + proc_pids("python3 -u -m arb run --live --unwind-only")
        except (OSError, subprocess.SubprocessError):
            pids = []
        log_path = self.cfg.db_path.parent / "engine.log"
        lines: list[str] = []
        if log_path.exists():
            with log_path.open("rb") as handle:
                handle.seek(0, 2)
                handle.seek(max(0, handle.tell() - 60_000))
                tail = handle.read().decode("utf-8", errors="replace").splitlines()[1:]
            lines = [l for l in tail if l.strip() and not any(n in l for n in LOG_NOISE)][-30:]
        return {"running": bool(pids), "pids": pids, "log": lines,
                "kill_file": self.cfg.kill_file.exists()}


def make_handler(state: DashboardState):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # keep the console quiet
            log.debug("dashboard %s", format % args)

        def _send(self, code: int, body: bytes, content_type: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, payload: dict) -> None:
            self._send(code, json.dumps(payload, default=str).encode(), "application/json")

        def do_POST(self):
            if self.path not in ("/api/square-off", "/api/trade", "/api/cancel-order", "/api/vb-control",
                                 "/api/unwind", "/api/unwind/cancel", "/api/unwind/allow", "/api/engine-control"):
                return self._send(404, b"not found", "text/plain")
            if not secrets.compare_digest(self.headers.get("X-Dashboard-Token", ""), state.token):
                return self._json(403, {"ok": False, "message": "Bad dashboard token; reload the page."})
            try:
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                if self.path == "/api/trade":
                    return self._json(200, state.trade(body))
                if self.path == "/api/engine-control":
                    return self._json(200, state.engine_control(str(body.get("engine") or ""), str(body.get("action") or "")))
                if self.path == "/api/unwind":
                    gid, mode = str(body.get("group_id") or ""), str(body.get("mode") or "now")
                    sets = int(body.get("sets") or 0)
                    target = body.get("target")
                    target = float(target) if target not in (None, "") else None
                    if mode == "watch":
                        if target is None:
                            return self._json(400, {"ok": False, "message": "A target set price is needed."})
                        p = state.unwind_plan(gid, sets, target)
                        if not p.get("ok"):
                            return self._json(200, p)
                        state.set_unwound(gid, True)
                        w = state.watcher.add(gid, p["race"], min(sets or p["sets_available"], p["sets_available"]), target)
                        return self._json(200, {"ok": True, "watch": w,
                                                "message": f"Watching {p['race']}: sells sets whenever they fetch >= {target:.3f}."})
                    return self._json(200, state.unwind_now(gid, sets, target))
                if self.path == "/api/unwind/cancel":
                    state.watcher.cancel(str(body.get("group_id") or ""))
                    return self._json(200, {"ok": True})
                if self.path == "/api/unwind/allow":
                    state.set_unwound(str(body.get("group_id") or ""), False)
                    return self._json(200, {"ok": True})
                if self.path == "/api/vb-control":
                    action = str(body.get("action") or "")
                    if action == "pause":
                        VB_KILL.touch()
                    elif action == "resume":
                        VB_KILL.unlink(missing_ok=True)
                    elif action == "unblock":
                        state.vb_unblock(str(body.get("exchange_id") or ""))
                    else:
                        return self._json(400, {"ok": False, "message": "action must be pause or resume"})
                    log.info("value bettor %s from the dashboard", action)
                    return self._json(200, {"ok": True, "paused": VB_KILL.exists()})
                if self.path == "/api/cancel-order":
                    return self._json(200, state.cancel_order(str(body.get("order_id") or "")))
                group_id = str(body.get("group_id") or "")
                if not group_id:
                    return self._json(400, {"ok": False, "message": "group_id required"})
                self._json(200, state.square_off(group_id))
            except Exception as exc:
                log.exception("dashboard POST failed")
                self._json(500, {"ok": False, "message": f"Failed: {exc}"})

        def do_GET(self):
            if self.path in ("/", "/index.html"):
                page = PAGE.read_text().replace("__DASHBOARD_TOKEN__", state.token)
                self._send(200, page.encode(), "text/html; charset=utf-8")
            elif self.path.startswith("/api/overview"):
                try:
                    self._json(200, state.overview())
                except Exception as exc:
                    log.exception("overview failed")
                    self._json(500, {"error": str(exc)})
            elif self.path.startswith("/api/exit-preview"):
                from urllib.parse import parse_qs, urlparse
                q = parse_qs(urlparse(self.path).query)
                try:
                    limit = q.get("limit", [""])[0]
                    avg = q.get("avg_cost", [""])[0]
                    self._json(200, state.preview(q.get("exchange_id", [""])[0], q.get("side", [""])[0],
                                                  int(q.get("qty", ["0"])[0] or 0),
                                                  float(limit) if limit else None,
                                                  float(avg) if avg else None))
                except Exception as exc:
                    log.exception("preview failed")
                    self._json(500, {"ok": False, "message": f"Preview failed: {exc}"})
            elif self.path.startswith("/api/engines"):
                self._json(200, state.engines())
            elif self.path.startswith("/api/arb-sets"):
                try:
                    self._json(200, state.arb_sets())
                except Exception as exc:
                    log.exception("arb sets failed")
                    self._json(500, {"error": str(exc)})
            elif self.path.startswith("/api/unwind/preview"):
                from urllib.parse import parse_qs, urlparse
                q = parse_qs(urlparse(self.path).query)
                try:
                    mp = q.get("min_price", [""])[0]
                    self._json(200, state.unwind_plan(q.get("group_id", [""])[0], int(q.get("sets", ["0"])[0] or 0),
                                                      float(mp) if mp else None))
                except Exception as exc:
                    log.exception("unwind preview failed")
                    self._json(500, {"ok": False, "message": f"Preview failed: {exc}"})
            elif self.path.startswith("/api/nb-state"):
                # Written every ~20 s by the news bettor (predictions-cup/news_bet); no API calls here.
                st, age = _state_age(NB_STATE)
                st.update(available=bool(st), age_s=age, high_impact=nb_high_impact(st) if st else [])
                self._json(200, st)
            elif self.path.startswith("/api/vb-state"):
                # Written every cycle by the value bettor (predictions-cup/value_bet); no API calls here.
                try:
                    vb_state = json.loads(VB_STATE.read_text())
                    vb_state["available"] = True
                    vb_state["age_s"] = round(time.time() - float(vb_state.get("updated_at") or 0), 1)
                    vb_state["paused"] = VB_KILL.exists()
                    vb_state["running"] = (_proc_running("python3 -u -m vb run --live")
                                           or _proc_running("python3 -u -m vb run"))
                except (FileNotFoundError, json.JSONDecodeError, ValueError):
                    vb_state = {"available": False}
                self._json(200, vb_state)
            elif self.path.startswith("/api/mm-state"):
                # Written every 2 s by the market maker (predictions-cup/market_maker); no API calls here.
                try:
                    mm_state = json.loads(MM_STATE.read_text())
                    mm_state["available"] = True
                    mm_state["age_s"] = round(time.time() - float(mm_state.get("updated_at") or 0), 1)
                    owned = (mm_state.get("accounting") or {}).get("owned") or {}
                    mm_state["site_view"] = state.mm_site_view({str(k): v for k, v in owned.items()})
                except (FileNotFoundError, json.JSONDecodeError, ValueError):
                    mm_state = {"available": False}
                self._json(200, mm_state)
            elif self.path.startswith("/api/square-off/preview"):
                from urllib.parse import parse_qs, urlparse
                group_id = (parse_qs(urlparse(self.path).query).get("group_id") or [""])[0]
                try:
                    self._json(200, state.square_off_preview(group_id))
                except Exception as exc:
                    log.exception("square-off preview failed")
                    self._json(500, {"ok": False, "message": f"Preview failed: {exc}"})
            elif self.path.startswith("/api/state"):
                try:
                    body = json.dumps(state.build(), default=str).encode()
                    self._send(200, body, "application/json")
                except Exception as exc:  # surface errors to the page, keep serving
                    log.exception("state build failed")
                    self._send(500, json.dumps({"error": str(exc)}).encode(), "application/json")
            else:
                self._send(404, b"not found", "text/plain")

    return Handler


def serve(cfg: Config, client, host: str = "127.0.0.1", port: int = 8765) -> None:
    state = DashboardState(cfg, client)
    threading.Thread(target=state.watcher.run, args=(state.watch_check,), daemon=True, name="unwind-watcher").start()
    server = ThreadingHTTPServer((host, port), make_handler(state))
    print(f"Dashboard: http://{host}:{port}   (Ctrl-C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()

