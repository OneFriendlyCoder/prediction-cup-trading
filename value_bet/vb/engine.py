"""The value-bet loop.

Every cycle (cfg.cycle_s):
  1. Kalshi prices for every mapped race (about 5 batched reads) -> fair value per leg
  2. our best bid/ask for all legs (3 reads) -> quick edge screen
  3. resting orders: finalize filled ones, cancel ones older than rest_s
  4. exits: positions whose bids now pay >= fair + exit_edge are sold (IOC)
  5. entries: best edges first (max max_orders_per_cycle), fresh book, size, place
  6. state JSON for the dashboard

Shadow mode (default) does everything except send orders: fills are simulated against the
live book at the moment of the decision, so the paper P&L is honest about available size.
"""
from __future__ import annotations

import json
import logging
import signal
import time
import uuid
from pathlib import Path

from arb.books import fetch_exchange_book, fetch_quotes
from arb.client import ApiClient, ApiError
from arb.detector import buy_ladder, sell_ladder
from arb.engine import resolve_tournament
from arb.executor import side_price_from_fill
from arb.groups import TITLE_RE, iter_pages, load_details_cache

from .kalshi import Kalshi, KalshiError
from .ledger import Ledger
from .mapping import Fair, build_mapping, compute_fair, kalshi_urls, leg_tickers, our_party
from .strategy import (Exposure, clamp, entry_signal, exit_signal, side_prob, size_order,
                       top_edges, walk)

log = logging.getLogger(__name__)


class Engine:
    def __init__(self, cfg, live: bool, client=None, kalshi=None):
        self.cfg = cfg
        self.live = live
        self.mode = "live" if live else "shadow"
        self.client = client or ApiClient(cfg.base_url, cfg.api_key, reads_per_minute=cfg.reads_per_minute,
                                          writes_per_minute=cfg.writes_per_minute)
        self.kalshi = kalshi or Kalshi(cfg.kalshi_base)
        self.ledger = Ledger(cfg.db_path)
        self.tournament: dict = {}
        self.markets: dict[str, dict] = {}
        self.mapping: dict = {}
        self.mapped_at = 0.0
        self.stop = False
        self.started = time.time()
        self.last_rows: list[dict] = []
        self.last_error: str | None = None
        self.kalshi_at: float | None = None
        self.kalshi_stale = False
        self.cycles = 0

    # ---- setup ----------------------------------------------------------------------

    def request_stop(self, signum=None, frame=None) -> None:
        self.stop = True

    def setup(self) -> None:
        self.tournament = resolve_tournament(self.client, self.cfg.tournament_slug)
        self.markets = self.load_markets()
        self.load_or_discover()

    def load_markets(self) -> dict[str, dict]:
        """exchange id -> {market_id, title, party, race} for our tournament."""
        details = load_details_cache(self.cfg.details_cache)
        out = {}
        params = {"limit": 100, "tournamentId": self.tournament["id"], "status": "open"}
        for market in iter_pages(self.client, "/markets", params):
            mid = str(market["id"])
            info = (details.get(mid) or {}).get("details") or {}
            match = TITLE_RE.match(str(market.get("title") or ""))
            race = info.get("raceName") or (match.group("race") if match else market.get("title"))
            party = info.get("winnerName") or (match.group("party") if match else "?")
            for exchange in market.get("exchanges") or []:
                out[str(exchange["id"])] = {"market_id": mid, "title": market.get("title"),
                                            "party": party, "race": race, "code": our_party(party)}
        return out

    def load_or_discover(self) -> None:
        try:
            saved = json.loads(self.cfg.mapping_path.read_text())
            if time.time() - saved["built_at"] < self.cfg.discover_every_s:
                self.mapping, self.mapped_at = saved["races"], saved["built_at"]
                return
        except (FileNotFoundError, KeyError, json.JSONDecodeError):
            saved = None
        try:
            self.discover()
        except KalshiError:
            if not saved:
                raise
            # Kalshi unreachable: keep valuing positions with the saved mapping (trading waits)
            self.mapping, self.mapped_at = saved["races"], saved["built_at"]
            log.warning("Kalshi unreachable: using the saved mapping from %s", time.ctime(saved["built_at"]))

    def discover(self) -> None:
        log.info("discovering Kalshi events (about 2 minutes)...")
        events = list(self.kalshi.open_events())
        self.mapping = build_mapping(events)
        self.mapped_at = time.time()
        self.cfg.mapping_path.parent.mkdir(parents=True, exist_ok=True)
        self.cfg.mapping_path.write_text(json.dumps({"built_at": self.mapped_at, "races": self.mapping}, indent=1))
        legs = self.legs()
        self.ledger.event("discover", f"{len(events)} Kalshi events, {len(self.mapping)} races, "
                                      f"{len(legs)}/{len(self.markets)} of our legs mapped")
        log.info("mapped %d of our %d legs to Kalshi", len(legs), len(self.markets))

    def legs(self) -> list[tuple[str, dict, dict]]:
        out = []
        for ex, meta in self.markets.items():
            entry = self.mapping.get(meta["race"])
            if entry and leg_tickers(entry, meta["code"]):
                out.append((ex, meta, entry))
        return out

    def unmapped(self) -> list[dict]:
        mapped = {ex for ex, _, _ in self.legs()}
        return [m for ex, m in self.markets.items() if ex not in mapped]

    # ---- account --------------------------------------------------------------------

    def account(self) -> dict:
        slug = self.tournament["slug"]
        tour = self.client.get(f"/tournaments/{slug}")
        positions = self.client.get(f"/tournaments/{slug}/portfolio/positions")
        summary = positions.get("summary") or {}
        cash = float(tour.get("myBalance") or 0)
        rows = positions.get("positions") or []
        return {"cash": cash, "bankroll": cash + float(summary.get("totalMarketValue") or 0),
                "pos": {str(r["exchangeId"]): int(round(float(r["quantity"]))) for r in rows}}

    def mm_owned(self) -> set[str]:
        try:
            state = json.loads(self.cfg.mm_state.read_text())
            return {str(k) for k in ((state.get("accounting") or {}).get("owned") or {})}
        except (FileNotFoundError, json.JSONDecodeError, ValueError):
            return set()

    def exposure(self, positions: dict) -> Exposure:
        exp = Exposure()
        for (ex, side), p in positions.items():
            if p["held"] > 0:
                exp.add(p["race"], ex, side, our_party(p["party"]), p["cost"])
        for o in self.ledger.open_orders(self.mode):          # resting buys count as committed
            if o["action"] == "buy":
                exp.add(o["race"], o["exchange_id"], o["side"], our_party(o["party"]),
                        (o["qty"] - (o["filled"] or 0)) * o["limit_price"])
        return exp

    # ---- orders ---------------------------------------------------------------------

    def place(self, ex: str, meta: dict, side: str, action: str, qty: int, limit: float,
              fair: float, edge: float, book) -> dict:
        base = {"ts": time.time(), "mode": self.mode, "exchange_id": ex, "race": meta["race"],
                "party": meta["party"], "side": side, "action": action, "qty": qty,
                "limit_price": limit, "fair": fair, "edge": edge}
        if not self.live:
            ladder = buy_ladder(book, side) if action == "buy" else sell_ladder(book, side)
            filled, cash = walk(ladder, qty, limit, buying=action == "buy")
            order = {**base, "order_id": f"shadow-{uuid.uuid4().hex[:12]}", "status": "closed",
                     "filled": filled, "avg_price": round(cash / filled, 5) if filled else None,
                     "closed_ts": time.time()}
            self.ledger.add_order(**order)
            return order
        resp = self.client.post("/orders", {
            "idempotencyKey": f"vb-{uuid.uuid4()}", "exchangeId": ex, "side": side, "action": action,
            "quantity": qty, "price": round(limit, 3), "tournamentId": str(self.tournament["id"])})
        filled = int(round(abs(float(resp.get("quantityTraded") or 0))))
        cash = abs(float(resp.get("totalCost") or 0))
        order = {**base, "order_id": str(resp.get("orderId")), "status": "open" if resp.get("open") else "closed",
                 "filled": filled, "avg_price": round(cash / filled, 5) if filled else None}
        self.ledger.add_order(**order)
        if order["status"] == "open" and action == "sell":      # exits are immediate-or-cancel
            self.finalize(order, cancel=True)
        return order

    def finalize(self, order: dict, cancel: bool) -> None:
        oid = order["order_id"]
        if cancel:
            try:
                self.client.delete(f"/orders/{oid}")
            except ApiError as exc:
                log.info("cancel %s: %s (probably already done)", oid, exc)
        report = self.client.get(f"/orders/{oid}/fills", {"limit": 1})
        filled = int(round(abs(float(report.get("totalQuantityFilled") or 0))))
        avg = side_price_from_fill(order["side"], report.get("avgFillPrice"), order["limit_price"]) if filled else None
        self.ledger.close_order(oid, filled, avg)
        self.ledger.event("order_closed", f"{order['action']} {filled}/{order['qty']} {order['side'].upper()} "
                                          f"{order['race']} / {order['party']} @ {avg}")

    def manage_open_orders(self) -> None:
        mine = self.ledger.open_orders(self.mode)
        if not mine or not self.live:
            return
        resting = {str(o["id"]) for o in (self.client.get("/orders", {
            "status": "open", "tournamentId": self.tournament["id"], "limit": 200}).get("data") or [])}
        now = time.time()
        for order in mine:
            if order["order_id"] not in resting:
                self.finalize(order, cancel=False)
            elif now - order["ts"] > self.cfg.rest_s and order["action"] == "buy":   # manual sells rest until filled
                self.finalize(order, cancel=True)

    # ---- one cycle ------------------------------------------------------------------

    def cycle(self) -> dict:
        cfg = self.cfg
        if time.time() - self.mapped_at > cfg.discover_every_s:
            try:
                self.discover()
            except KalshiError as exc:
                log.warning("re-discovery failed, keeping the current mapping: %s", exc)
        legs = self.legs()
        paused = cfg.kill_file.exists()
        tickers = sorted({t for _, _, entry in legs for t in entry["markets"]})
        cache = cfg.state_path.with_name("kalshi_prices.json")
        try:
            prices = self.kalshi.markets(tickers)
            self.kalshi_at, self.kalshi_stale = time.time(), False
            cache.write_text(json.dumps({"at": self.kalshi_at, "prices": prices}))
        except KalshiError as exc:
            # Kalshi unreachable: value positions on our own live prices, show the last Kalshi
            # prices as stale, and trade nothing until fresh prices are back.
            try:
                saved = json.loads(cache.read_text())
            except (FileNotFoundError, json.JSONDecodeError):
                saved = {"at": None, "prices": {}}
            prices, self.kalshi_at, self.kalshi_stale = saved["prices"], saved["at"], True
            self.last_error = f"Kalshi unreachable ({exc}); not trading"
        tid = str(self.tournament["id"])
        quotes = fetch_quotes(self.client, [ex for ex, _, _ in legs], tid)
        acct = self.account()
        self.manage_open_orders()
        positions = self.ledger.positions(self.mode)
        exposure = self.exposure(positions)
        mm = self.mm_owned()
        busy = {o["exchange_id"] for o in self.ledger.open_orders(self.mode)}
        blocked = self.ledger.blocked()
        now = time.time()

        rows, fairs = [], {}
        for ex, meta, entry in legs:
            fair = compute_fair(entry, meta["code"], prices, cfg)
            if self.kalshi_stale:
                fair.ok = False
                fair.reason = "Kalshi unreachable: last price " + (
                    time.strftime("%d %b %H:%M", time.localtime(self.kalshi_at)) if self.kalshi_at else "unknown")
            elif paused:                   # paused: keep pricing and valuing, never trade
                fair.ok = False
                fair.reason = "paused (KILL file)"
            fairs[ex] = fair
            q = quotes.get(ex)
            bid, ask = (q.bid, q.ask) if q else (None, None)
            event_url, series_url = kalshi_urls(entry)
            row = {"exchange_id": ex, "race": meta["race"], "party": meta["party"], "kalshi_event": entry["event"],
                   "kalshi_title": entry.get("title"), "kalshi_url": event_url, "kalshi_series_url": series_url,
                   "kalshi_tickers": list(fair.tickers),
                   "fair": fair.prob, "spread": fair.spread, "volume": fair.volume, "ok": fair.ok,
                   "reason": fair.reason, "bid": bid, "ask": ask, "edge_yes": None, "edge_no": None, "need": None}
            if fair.prob is not None:
                e = top_edges(fair.prob, fair.spread or 0.0, bid, ask, cfg)
                row.update(edge_yes=e["yes"], edge_no=e["no"], need=e["need"])
            rows.append(row)

        # Exits first: they free cash and risk budget.
        for (ex, side), p in positions.items():
            fair = fairs.get(ex)
            if p["held"] <= 0 or not fair or not fair.ok or ex in busy or ex in blocked:
                continue
            held = p["held"]
            if self.live:              # never sell more than the account holds on that side
                acct_qty = acct["pos"].get(ex, 0)
                held = min(held, acct_qty if side == "yes" else -acct_qty)
                if held <= 0:
                    continue
            q = quotes.get(ex)
            top = (q.bid if side == "yes" else (1 - q.ask if q.ask is not None else None)) if q else None
            target = side_prob(clamp(fair.prob, cfg.tail_floor), side) + cfg.exit_edge
            if top is None or top < target - 0.005:
                continue
            book = fetch_exchange_book(self.client, ex, tid, 50)
            sig = exit_signal(book, fair.prob, side, held, cfg)
            if sig:
                qty, limit = sig
                meta = self.markets[ex]
                order = self.place(ex, meta, side, "sell", qty, limit, fair.prob, round(limit - p["avg_cost"], 4), book)
                self.ledger.event("exit", f"sell {order['filled']}/{qty} {side.upper()} {meta['race']} / "
                                          f"{meta['party']} at >= {limit} (fair {fair.prob:.3f}, cost {p['avg_cost']:.3f})")

        # Entries: best top-of-book edge first.
        def best_edge(r):
            return max(v for v in (r["edge_yes"], r["edge_no"], -9) if v is not None) - (r["need"] or 0)
        candidates = sorted((r for r in rows if r["ok"] and r["need"] is not None and best_edge(r) >= 0),
                            key=best_edge, reverse=True)
        placed = 0
        for row in candidates:
            if placed >= cfg.max_orders_per_cycle:
                break
            ex = row["exchange_id"]
            meta = self.markets[ex]
            fair = fairs[ex]
            decision, reason, qty, entry = "skip", "", 0, None
            if ex in blocked:
                reason = f"blocked: {blocked[ex]['reason']}"
            elif ex in mm:
                reason = "market maker trades this leg"
            elif ex in busy:
                reason = "order already resting"
            else:
                book = fetch_exchange_book(self.client, ex, tid, 50)
                entry = entry_signal(book, fair.prob, fair.spread or 0.0, cfg)
                acct_qty = acct["pos"].get(ex, 0)
                if entry is None:
                    reason = "edge gone on the full book"
                elif (entry.side == "yes" and acct_qty < 0) or (entry.side == "no" and acct_qty > 0):
                    reason = f"account holds the other side ({acct_qty}): would unwind another strategy"
                else:
                    qty, reason = size_order(entry, acct["bankroll"], acct["cash"], exposure,
                                             meta["race"], ex, meta["code"], cfg)
                    if qty:
                        order = self.place(ex, meta, entry.side, "buy", qty, entry.limit, fair.prob, entry.edge, book)
                        cost = (order["filled"] or 0) * (order["avg_price"] or entry.limit)
                        exposure.add(meta["race"], ex, entry.side, meta["code"],
                                     cost + (qty - (order["filled"] or 0)) * entry.limit * (order["status"] == "open"))
                        decision, placed = "buy", placed + 1
                        self.ledger.event("entry", f"buy {order['filled']}/{qty} {entry.side.upper()} {meta['race']} / "
                                                   f"{meta['party']} limit {entry.limit} (fair {entry.q:.3f}, best "
                                                   f"{entry.best}, edge {entry.edge:+.3f})"
                                                   + (" - rest resting" if order["status"] == "open" else ""))
            self.ledger.signal(ts=now, mode=self.mode, exchange_id=ex, race=meta["race"], party=meta["party"],
                               side=entry.side if entry else None, fair=fair.prob, spread=fair.spread,
                               our_bid=row["bid"], our_ask=row["ask"], edge=entry.edge if entry else best_edge(row),
                               need=row["need"], qty=qty, decision=decision, reason=reason)
            row["decision"], row["decision_reason"] = decision, reason

        self.last_rows = rows
        self.cycles += 1
        state = self.write_state(acct, quotes, fairs)
        return state

    # ---- state ----------------------------------------------------------------------

    def write_state(self, acct: dict, quotes: dict, fairs: dict[str, Fair]) -> dict:
        positions = self.ledger.positions(self.mode)
        pos_rows, unreal_bid, unreal_fair, realized = [], 0.0, 0.0, 0.0
        for (ex, side), p in positions.items():
            realized += p["realized"]
            if p["held"] <= 0:
                continue
            q, fair = quotes.get(ex), fairs.get(ex)
            bid_side = (q.bid if side == "yes" else (1 - q.ask if q.ask is not None else None)) if q else None
            fair_side = side_prob(clamp(fair.prob, self.cfg.tail_floor), side) if fair and fair.prob is not None else None
            u_bid = p["held"] * (bid_side - p["avg_cost"]) if bid_side is not None else None
            u_fair = p["held"] * (fair_side - p["avg_cost"]) if fair_side is not None else None
            unreal_bid += u_bid or 0.0
            unreal_fair += u_fair or 0.0
            kalshi_side = side_prob(fair.prob, side) if fair and fair.prob is not None else None
            pos_rows.append({**p, "bid": bid_side, "fair": fair_side, "kalshi": kalshi_side, "unrealized_bid": u_bid,
                             "unrealized_fair": u_fair})
        state = {
            "updated_at": time.time(), "started_at": self.started, "mode": self.mode, "cycles": self.cycles,
            "bankroll": acct["bankroll"], "cash": acct["cash"], "mapped_at": self.mapped_at,
            "kalshi_at": self.kalshi_at, "kalshi_stale": self.kalshi_stale, "paused": self.cfg.kill_file.exists(),
            "mapped_legs": len(self.legs()), "our_legs": len(self.markets),
            "pnl": {"realized": round(realized, 4), "unrealized_at_bid": round(unreal_bid, 4),
                    "expected_at_fair": round(unreal_fair, 4)},
            "positions": pos_rows,
            "rows": sorted(self.last_rows, key=lambda r: -max(v for v in (r["edge_yes"], r["edge_no"], -9) if v is not None)),
            "orders": self.ledger.orders(self.mode, 500),
            "events": self.ledger.events(50),
            "blocked": list(self.ledger.blocked().values()),
            "last_error": self.last_error,
            "config": {k: v for k, v in self.cfg.__dict__.items()
                       if isinstance(v, (int, float, bool, str)) and k not in ("api_key",)},
        }
        self.cfg.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.cfg.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, default=str))
        tmp.replace(self.cfg.state_path)
        return state

    # ---- main loop ------------------------------------------------------------------

    def run(self, once: bool = False) -> None:
        signal.signal(signal.SIGTERM, self.request_stop)
        signal.signal(signal.SIGINT, self.request_stop)
        while not self.stop:          # Kalshi or the API unreachable at start: wait, don't exit
            try:
                self.setup()
                break
            except (ApiError, KalshiError) as exc:
                self.last_error = f"setup failed, retrying in 60 s: {exc}"
                log.warning(self.last_error)
                for _ in range(60):
                    if self.stop:
                        return
                    time.sleep(1)
        self.ledger.event("start", f"{self.mode} mode")
        while not self.stop:
            started = time.time()           # KILL file: the cycle still runs but places no orders
            try:
                self.cycle()
                if not self.kalshi_stale:
                    self.last_error = None
            except (ApiError, KalshiError) as exc:
                self.last_error = str(exc)
                log.warning("cycle failed: %s", exc)
            except Exception as exc:                     # keep running; log the bug
                self.last_error = repr(exc)
                log.exception("cycle crashed")
            if once:
                break
            while not self.stop and time.time() - started < self.cfg.cycle_s:
                time.sleep(1)
        self.ledger.event("stop", "graceful stop")
        log.info("stopped")
