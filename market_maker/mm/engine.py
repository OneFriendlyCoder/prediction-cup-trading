"""The market maker: feed -> books + stats -> selection -> quotes -> risk -> orders -> fills.

Loops (asyncio):
  feeds        market channels for every market (books + trades) and the user channel (fills)
  resync       REST orderbook refetch on gaps / reconnects (rtbooks rules)
  selector     every 5 min: pick legs to quote (+ always keep legs we hold inventory in)
  quoter       every 1 s: risk checks, plan quotes, refresh orders when needed
  markouts     price 30 s / 60 s after each fill -> toxicity rules
  reconciler   every 60 s (live): REST positions vs our inventory
  state        every 2 s: data/mm_state.json for the dashboard
  token        re-mint the realtime token before expiry
"""
from __future__ import annotations

import asyncio
import json
import math
import logging
import subprocess
import time
from dataclasses import replace
from datetime import datetime, timezone
from collections import deque
from datetime import datetime, timezone

from arb.client import ApiClient, ApiError
from arb.engine import resolve_tournament
from .feed import Connection, socket_url
from .markets import market_rows
from .rtbooks import BookStore, classify_batch, parse_at

from .accounting import Books, iso_to_ts, kind_from_order, rebuild, sync_fills
from .config import MMConfig
from .inventory import Inventory, Markouts
from .ledger import Ledger, write_state
from .orders import OrderManager, QuoteSpec
from .adverse import SideRisk, assess
from .sizing import Sizing, leg_config, size_for
from .avellaneda import estimate_k, estimate_sigma2, plan_quote_as
from .optimal import Params as FNParams, calibrate as fn_calibrate, plan_quote_fn, solve as fn_solve
from .quoting import QuotePlan, base_size_for, microprice, plan_quote, strip_own, width_floor
from .stats import LegStats, bootstrap_from_recorder, select_markets

log = logging.getLogger(__name__)


def arb_engine_running() -> bool:
    from arb.dashboard import proc_pids
    return bool(proc_pids("python3 -u -m arb run --live") or proc_pids("python3 -u -m arb run --live --unwind-only"))


def foreign_order_ids(paths) -> set[str]:
    """Order ids placed by the other strategies (arb engine executions, value-bet orders,
    manual arb square-offs / unwinds): their fills are never the market maker's."""
    import json as _json
    import sqlite3 as _sqlite3
    out: set[str] = set()
    for path in paths:
        if not path.exists():
            continue
        try:
            conn = _sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
        except _sqlite3.Error:
            continue
        try:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "executions" in tables:
                for (resp,) in conn.execute("SELECT response_json FROM executions"):
                    data = _json.loads(resp or "null")
                    for item in data if isinstance(data, list) else []:
                        if isinstance(item, dict) and item.get("orderId") is not None:
                            out.add(str(item["orderId"]))
            if "manual_orders" in tables:
                out.update(str(r[0]) for r in conn.execute("SELECT order_id FROM manual_orders"))
            if "orders" in tables and "mode" in {r[1] for r in conn.execute("PRAGMA table_info(orders)")}:
                out.update(str(r[0]) for r in conn.execute("SELECT order_id FROM orders WHERE mode='live'"))
        except (_sqlite3.Error, ValueError):
            pass
        finally:
            conn.close()
    return out


class MarketMaker:
    def __init__(self, cfg: MMConfig, live: bool, client: ApiClient | None = None):
        self.cfg = cfg
        self.live = live
        self.client = client or ApiClient(cfg.base_url, cfg.api_key, reads_per_minute=cfg.reads_per_minute,
                                          writes_per_minute=cfg.writes_per_minute, timeout=cfg.order_timeout_s,
                                          in_flight_wait=cfg.in_flight_wait_s)
        self.ledger = Ledger(cfg.db_path)
        self.books = BookStore()
        self.stats: dict[str, LegStats] = {}
        self.inv = Inventory()
        self.markouts = Markouts(cfg.markout_horizons)
        self.om: OrderManager | None = None
        self.tournament: dict = {}
        self.meta: dict[str, dict] = {}                 # exchange -> market row
        self.market_exchange: dict[str, str] = {}       # market -> exchange
        self.group_legs: dict[str, list[str]] = {}
        self.baseline: dict[str, int] = {}             # positions held before we started (not ours)
        self.excluded_groups: set[str] = set()
        self.selected: list[str] = []
        self.fn_models: dict[str, dict] = {}       # exchange -> solved Feil-Nendel model (quote_model "fn")
        self.scores: dict[str, float] = {}
        self.plans: dict[str, QuotePlan] = {}
        self.flags: dict[str, dict] = {}                # per-leg: pulled_until, join_until, dropped, ...
        self.history: dict[str, deque] = {}
        self.connections: list[Connection] = []
        self.user_channel = ""
        self.token: dict = {}
        self.resync_queue: dict[str, float] = {}
        self.user_revision: int | None = None
        self.seen_fills: set[tuple] = set()
        self.fill_rows: dict[int, int] = {}             # id(markout dict) -> ledger row
        self.status = "starting"
        self.stop_reason = ""
        self.started = time.time()
        self.cash_probe: dict = {}
        self.last_error = ""
        self.dirty = True
        self.reconcile_soon = False
        self.pending_fills: list[tuple[float, dict]] = []   # fills whose order id we don't know yet
        self.risks: dict[str, SideRisk] = {}
        self.sizings: dict[str, Sizing] = {}
        self.leg_cfgs: dict = {}
        self.selected_since: dict[str, float] = {}
        self.books_rebuilt: Books | None = None
        self.rebuilt_at = 0.0

    # ---- setup -----------------------------------------------------------------------------

    def flag(self, ex: str) -> dict:
        return self.flags.setdefault(ex, {"pulled_until": 0.0, "join_until": 0.0, "dropped": False,
                                          "over_since": None, "max_since": None, "reason": ""})

    async def setup(self) -> None:
        if self.live and arb_engine_running():
            raise SystemExit("Refusing to start LIVE: the arb engine is running on the same key. "
                             "Stop it first (its orders would be cancelled by our tournament-wide refresh).")
        self.tournament = await asyncio.to_thread(resolve_tournament, self.client, self.cfg.tournament_slug)
        tid = str(self.tournament["id"])
        rows = await asyncio.to_thread(market_rows, self.client, tid, self.cfg.details_cache)
        for row in rows:
            self.meta[row["exchange_id"]] = row
            self.market_exchange[row["market_id"]] = row["exchange_id"]
            self.group_legs.setdefault(row["group_id"], []).append(row["exchange_id"])
        # Our own inventory (from earlier sessions too) is rebuilt from the exchange's fills.
        # Everything else held at start belongs to other strategies: never quote those races.
        books = await self.rebuild_books()
        self.apply_books(books, log_diffs=False)
        positions = (await asyncio.to_thread(
            self.client.get, f"/tournaments/{self.tournament['slug']}/portfolio/positions")).get("positions") or []
        for p in positions:
            ex = str(p["exchangeId"])
            self.baseline[ex] = int(round(float(p["quantity"]))) - books.pos.get(ex, 0)
            if ex in self.meta and self.baseline[ex] != 0:
                self.excluded_groups.add(self.meta[ex]["group_id"])
        self.om = OrderManager(self.client, tid, self.cfg, self.live)
        self.token = await asyncio.to_thread(self.client.post, "/realtime/token")
        self.user_channel = self.token["channels"]["user"]
        since = time.time() - self.cfg.stats_window_s
        self.stats = await asyncio.to_thread(bootstrap_from_recorder, self.cfg.recorder_db, since)

        channels = [f"tournament:{tid}:market:{mid}" for mid in sorted(self.market_exchange, key=int)]
        size = self.cfg.channels_per_socket
        groups = [channels[i:i + size] for i in range(0, len(channels), size)] + [[self.user_channel]]
        for chunk in groups:
            self.connections.append(Connection(
                index=len(self.connections), channels=chunk,
                url_provider=lambda: socket_url(self.token["supabaseUrl"], self.token["anonKey"]),
                token_provider=lambda: self.token["token"],
                on_message=self.on_message, on_state=self.on_state))
        mode = "LIVE" if self.live else "SHADOW"
        self.ledger.event("start", detail=f"{mode}; {len(self.meta)} legs; excluded races: {len(self.excluded_groups)}; "
                                          f"bootstrapped stats for {len(self.stats)} legs")
        log.info("%s market maker: %d legs, %d races excluded (existing positions), stats bootstrap %d legs",
                 mode, len(self.meta), len(self.excluded_groups), len(self.stats))
        self.status = "running"

    # ---- feed --------------------------------------------------------------------------------

    def enqueue_resync(self, market_ids) -> None:
        now = time.time()
        for mid in market_ids:
            self.resync_queue.setdefault(str(mid), now)

    async def on_state(self, conn: Connection, state: str) -> None:
        self.ledger.event(state, detail=f"socket {conn.index}")
        if state == "connected":
            for ch in conn.channels:
                self.books.revisions.pop(ch, None)
            self.enqueue_resync(ch.rsplit(":", 1)[-1] for ch in conn.channels if ch != self.user_channel)
            if self.user_channel in conn.channels:
                self.user_revision = None
                self.dirty = True
        else:
            # Docs: no replay after a disconnect; treat quoted legs as stale until resynced.
            for ex in self.selected:
                self.flag(ex)["reason"] = "feed reconnecting"

    def on_message(self, channel: str, event: str, payload: dict) -> None:
        now = time.time()
        if channel == self.user_channel:
            if event == "account_batch":
                self.on_account_batch(payload, now)
            return
        market_id = channel.rsplit(":", 1)[-1]
        if event == "market_batch":
            self.on_market_batch(channel, market_id, payload, now)
        elif event in ("book_dirty", "phx_error", "phx_close"):
            self.enqueue_resync([market_id])

    def _record_tob(self, book, now: float) -> None:
        tob = book.tob()
        stats = self.stats.setdefault(book.exchange_id, LegStats())
        if not stats.tob or stats.tob[-1][1:] != tob:
            stats.add_tob(now, *tob)
        if book.exchange_id in self.selected:
            self.dirty = True

    def on_market_batch(self, channel: str, market_id: str, payload: dict, now: float) -> None:
        verdict, last = classify_batch(self.books.revisions.get(channel), payload.get("delivery") or {},
                                       bool(payload.get("resyncRequired")))
        self.books.revisions[channel] = last
        for raw in payload.get("books") or []:
            book = self.books.apply_push(raw, market_id, now)
            if book is not None:
                self._record_tob(book, now)
        if verdict == "duplicate":
            return
        if verdict in ("gap", "resync"):
            self.enqueue_resync([market_id])
        for trade in payload.get("trades") or []:
            ex = str(trade.get("exchangeId"))
            if trade.get("sequence") is None:
                self.enqueue_resync([market_id])
            self.stats.setdefault(ex, LegStats()).add_trade(now, trade.get("price"), trade.get("quantity"))
            if not self.live and self.om:
                for oid, spec, qty in self.om.simulate_trade(ex, float(trade.get("price") or 0),
                                                             abs(float(trade.get("quantity") or 0))):
                    self.om.on_fill(oid, qty)
                    self.record_fill(oid, spec, spec.price, qty, now, simulated=True)

    def on_account_batch(self, payload: dict, now: float) -> None:
        verdict, last = classify_batch(self.user_revision, payload.get("delivery") or {},
                                       bool(payload.get("resyncRequired")))
        self.user_revision = last
        if verdict in ("gap", "resync"):
            self.ledger.event("user_gap", detail="missed account updates: positions will be reconciled")
            self.reconcile_soon = True
        if verdict == "duplicate" or not self.live or not self.om:
            return
        for fill in payload.get("fills") or []:
            key = (fill.get("orderId"), fill.get("executedAt"), fill.get("price"), fill.get("quantity"))
            if key in self.seen_fills:
                continue
            self.seen_fills.add(key)
            if not self.attribute_fill(fill, now):
                # Often the quote filled while its slow batch was still being placed, so we don't
                # know its order id yet: hold it until the batch confirms (or the rebuild catches it).
                self.pending_fills.append((now, fill))

    def attribute_fill(self, fill: dict, now: float) -> bool:
        """Book a live fill if it is one of our orders. Returns False if the order id is unknown."""
        oid = str(fill.get("orderId"))
        if not self.om or oid not in self.om.known:
            return False
        qty = int(round(abs(float(fill.get("quantity") or 0))))
        spec = self.om.on_fill(oid, qty)
        if spec is not None and qty:
            # account_batch fill prices are YES-denominated, which is how we quote.
            self.record_fill(oid, spec, float(fill.get("price") or spec.price), qty, now, simulated=False)
        return True

    def attribute_pending(self, now: float) -> None:
        keep = []
        for received, fill in self.pending_fills:
            if self.attribute_fill(fill, now):
                continue
            if now - received < self.cfg.pending_fill_ttl_s:
                keep.append((received, fill))
        self.pending_fills = keep

    def record_fill(self, order_id: str, spec: QuoteSpec, price: float, qty: int, now: float,
                    simulated: bool) -> None:
        plan = self.plans.get(spec.exchange_id)
        fair = plan.fair if plan else None
        self.inv.apply_fill(spec.exchange_id, spec.kind, price, qty, fair, now)
        row = self.ledger.fill(now, order_id, spec.exchange_id, spec.kind, price, qty, fair, simulated)
        mark = self.markouts.add(now, spec.exchange_id, spec.kind, price, qty)
        self.fill_rows[id(mark)] = row
        self.dirty = True
        log.info("%sfill %s %s %d @ %.3f (pos now %d)", "sim " if simulated else "", spec.exchange_id,
                 spec.kind, qty, price, self.inv.pos.get(spec.exchange_id, 0))

    # ---- helpers -----------------------------------------------------------------------------

    def book_ex_own(self, ex: str):
        book = self.books.books.get(ex)
        if book is None:
            return None, None
        own_bids, own_asks = self.om.own_levels(ex) if (self.om and self.live) else ({}, {})
        return strip_own(book.bids, own_bids), strip_own(book.asks, own_asks)

    def mid(self, ex: str) -> float | None:
        bids, asks = self.book_ex_own(ex)
        if not bids or not asks:
            return None
        return (bids[0][0] + asks[0][0]) / 2

    def stale(self, ex: str) -> bool:
        market_id = self.meta[ex]["market_id"]
        if market_id in self.resync_queue:
            return True
        return not any(c.connected for c in self.connections if any(ch.endswith(f":{market_id}") for ch in c.channels))

    # ---- loops ---------------------------------------------------------------------------------

    async def resync_worker(self) -> None:
        while True:
            if not self.resync_queue:
                await asyncio.sleep(0.5)
                continue
            market_id, queued = min(self.resync_queue.items(), key=lambda kv: kv[1])
            self.resync_queue.pop(market_id, None)
            ex = self.market_exchange.get(market_id)
            if ex is None:
                continue
            held = self.books.books.get(ex)
            if held is not None and held.source == "ws" and held.updated > queued:
                continue
            try:
                payload = await asyncio.to_thread(self.client.get, f"/exchanges/{ex}/orderbook",
                                                  {"tournamentId": self.tournament["id"], "depth": self.cfg.resync_depth})
            except ApiError as exc:
                self.last_error = f"resync {ex}: {exc}"
                self.resync_queue.setdefault(market_id, time.time() + 5)
                await asyncio.sleep(1)
                continue
            now = time.time()
            book = self.books.apply_rest(ex, market_id, payload, now)
            if book is not None:
                self._record_tob(book, now)

    def complement_check(self, ex: str) -> str | None:
        """2-party race: our fair must sit inside the other party's implied range
        [1 - ask_other, 1 - bid_other], widened by max_complement_gap_ticks. Returns a reason or None."""
        legs = self.group_legs.get(self.meta[ex]["group_id"], [ex])
        if len(legs) != 2:
            return None
        bids, asks = self.book_ex_own(ex)
        other = next(o for o in legs if o != ex)
        ob, oa = self.book_ex_own(other)
        fair = microprice(bids or [], asks or [])
        if fair is None or not ob or not oa:
            return None
        gap = self.cfg.max_complement_gap_ticks * self.cfg.tick
        lo, hi = 1 - oa[0][0] - gap, 1 - ob[0][0] + gap
        if fair < lo - 1e-9 or fair > hi + 1e-9:
            return f"race prices disagree: fair {fair:.3f} outside {lo:.3f}-{hi:.3f} implied by the other party"
        return None

    def run_selection(self, now: float) -> int:
        summaries, spreads, mids = {}, {}, {}
        for ex, st in self.stats.items():
            st.prune(now, self.cfg.stats_window_s)
            summaries[ex] = st.summary(now, self.cfg.stats_window_s, self.cfg.tick)
            bids, asks = self.book_ex_own(ex)
            spreads[ex] = (self.cfg.ticks(asks[0][0]) - self.cfg.ticks(bids[0][0])) if bids and asks else None
            mids[ex] = ((bids[0][0] + asks[0][0]) / 2) if bids and asks else None
        dropped = {ex for ex, f in self.flags.items() if f["dropped"]}
        blocked = {}
        for ex in summaries:
            if ex in self.meta:
                reason = self.complement_check(ex)
                if reason:
                    blocked[ex] = "race prices disagree"
        diag: dict[str, int] = {}
        chosen = select_markets(summaries, spreads, mids, self.meta, self.excluded_groups, dropped, self.cfg,
                                blocked=blocked, diag=diag)
        ranked = [ex for ex, _, _ in chosen]
        # Sticky: keep a market at least min_selected_s while it still qualifies.
        sticky = [ex for ex in self.selected if ex in self.scores_prev_ok(chosen, summaries, spreads, mids, dropped,
                                                                          blocked)
                  and now - self.selected_since.get(ex, now) < self.cfg.min_selected_s]
        # Only real positions count toward the cap; dust (< dust_shares) is closed separately.
        inventory_legs = [ex for ex, pos in self.inv.pos.items() if abs(pos) >= self.cfg.dust_shares]
        room = len(inventory_legs) < self.cfg.max_inventory_legs
        picked: list[str] = []
        for ex in sticky + ranked:
            if ex in picked or len(picked) >= self.cfg.max_markets:
                continue
            is_new = ex not in self.selected
            if is_new and not room and ex not in inventory_legs:
                continue                    # clear existing inventory before taking new markets
            picked.append(ex)
        self.scores = {ex: dict((e, s) for e, s, _ in chosen).get(ex, 0.0) for ex in picked}
        for ex in picked:
            self.selected_since.setdefault(ex, now)
        for ex in list(self.selected_since):
            if ex not in picked:
                self.selected_since.pop(ex, None)
        keep = [ex for ex, pos in self.inv.pos.items() if pos != 0 and ex not in self.scores]
        if not room:
            diag["new markets paused: inventory in too many legs"] = len(inventory_legs)
        new = picked + keep
        chosen = [(ex, self.scores[ex], "") for ex in picked]
        books = len(self.books.books)
        if not chosen:
            detail = f"no market qualified ({books}/{len(self.meta)} books loaded); legs failing: {json.dumps(diag)}"
            self.ledger.event("selection_empty", detail=detail)
            log.info("selection: %s", detail)
        elif new != self.selected:
            self.ledger.event("selection", detail=json.dumps(
                [{"ex": ex, "race": self.meta[ex]["race"], "party": self.meta[ex]["party"],
                  "score": self.scores.get(ex)} for ex in new]))
            log.info("selected: %s", ", ".join(f"{self.meta[ex]['race']} / {self.meta[ex]['party']}" for ex in new))
        self.selected = new
        self.dirty = True
        return len(chosen)

    def scores_prev_ok(self, chosen, summaries, spreads, mids, dropped, blocked) -> set[str]:
        """Previously selected legs that would still pass every filter (ignoring the top-N cut)."""
        ok = set()
        for ex in self.selected:
            single = select_markets({ex: summaries.get(ex) or {}}, spreads, mids, self.meta,
                                    self.excluded_groups, dropped, self.cfg, blocked=blocked)
            if single:
                ok.add(ex)
        return ok

    def books_ready(self) -> bool:
        return len(self.books.books) >= self.cfg.books_ready_fraction * max(1, len(self.meta))

    async def selector(self) -> None:
        # First selection needs current books (not just history): wait until most have arrived.
        start = time.time()
        while not self.books_ready() and time.time() - start < self.cfg.books_ready_timeout_s:
            await asyncio.sleep(1.0)
        if not self.stats:
            await asyncio.sleep(max(0.0, self.cfg.warmup_s - (time.time() - start)))
        log.info("first selection after %.0fs with %d/%d books loaded",
                 time.time() - start, len(self.books.books), len(self.meta))
        while True:
            chosen = self.run_selection(time.time())
            await asyncio.sleep(self.cfg.select_every_s if chosen else self.cfg.select_retry_s)

    def fast_move(self, ex: str, now: float) -> bool:
        st = self.stats.get(ex)
        if not st:
            return False
        then, current = st.mid_at(now - self.cfg.fast_move_window_s), st.mid_at(now)
        return then is not None and current is not None and \
            abs(current - then) >= self.cfg.fast_move_ticks * self.cfg.tick - 1e-9

    def _skip(self, ex: str, reason: str) -> QuotePlan:
        """A no-quote plan that still carries the book, so the dashboard always shows prices."""
        plan = QuotePlan(reason=reason)
        bids, asks = self.book_ex_own(ex)
        if bids:
            plan.best_bid = bids[0][0]
        if asks:
            plan.best_ask = asks[0][0]
        fair = microprice(bids or [], asks or [])
        plan.fair = round(fair, 4) if fair is not None else None
        return plan

    def plan_leg(self, ex: str, now: float) -> QuotePlan:
        f = self.flag(ex)
        pos = self.inv.pos.get(ex, 0)
        if f["dropped"] and pos == 0:
            return self._skip(ex, "dropped: toxic fills")
        if now < f["pulled_until"]:
            return self._skip(ex, "pulled after a fast move")
        if self.stale(ex):
            return self._skip(ex, "feed stale / resync pending")
        bids, asks = self.book_ex_own(ex)
        if not bids or not asks:
            return self._skip(ex, "empty book side")
        reason = self.complement_check(ex)
        if reason and pos == 0:          # with inventory we still quote, to be able to work it off
            return self._skip(ex, reason)

        legs = self.group_legs.get(self.meta[ex]["group_id"], [ex])
        st = self.stats.get(ex) or LegStats()
        vol = st.volatility_ticks(now, self.cfg.vol_window_s, self.cfg.tick)
        floor = width_floor(vol, self.cfg)
        summary = st.summary(now, self.cfg.stats_window_s, self.cfg.tick) if st.tob else {}
        typical = (summary.get("tw_bid_qty", 0) + summary.get("tw_ask_qty", 0)) / 2 if summary else \
            (bids[0][1] + asks[0][1]) / 2
        mode = "join" if now < f["join_until"] else "improve"

        # Size management: bigger quotes (and proportionally bigger limits) in wide, deep, active,
        # non-toxic markets.
        risk = assess(ex, st, self.markouts, bids, asks, now, self.cfg)
        self.risks[ex] = risk
        market_w = self.cfg.ticks(asks[0][0]) - self.cfg.ticks(bids[0][0])
        sizing = size_for(summary, bids[0][1], asks[0][1], market_w,
                          adverse=bool(risk.bid_back or risk.ask_back) or mode == "join", cfg=self.cfg,
                          track=self.markouts.leg_stats(ex, now, self.cfg.adverse_window_s))
        self.sizings[ex] = sizing
        lcfg = leg_config(self.cfg, sizing)
        if self.cfg.quote_model == "fn":          # the paper's model sets its own size (Delta) and limit (Q)
            lcfg = replace(self.cfg, max_inventory=self.cfg.fn_Q)
        self.leg_cfgs[ex] = lcfg

        # Inventory timers: reduce-only after a while near the limit.
        limit = lcfg.max_inventory
        if abs(pos) > self.cfg.reduce_only_fraction * limit:
            f["over_since"] = f["over_since"] or now
        else:
            f["over_since"] = None
        reduce_only = bool(f["over_since"] and now - f["over_since"] >= self.cfg.reduce_only_after_s)
        if (ex not in self.scores or reason) and pos != 0:
            reduce_only = True          # not selected / race disagrees: only work the inventory off
        if self.cfg.quote_model == "fn":
            model = self.fn_models.get(ex)
            if not model or "sol" not in model:
                return self._skip(ex, "calibrating the optimal model" + (f" ({model['error']})" if model and model.get("error") else ""))
            plan = plan_quote_fn(bids, asks, pos, model, now, self.cfg, reduce_only)
        elif self.cfg.quote_model == "as":
            sigma2 = estimate_sigma2(st, now, self.cfg.as_sigma_window_s, self.cfg.as_sigma_step_s,
                                     self.cfg.as_sigma2_floor)
            k = estimate_k(st, now, self.cfg.as_k_window_s, self.cfg.tick, self.cfg.as_k_default,
                           self.cfg.as_k_min, self.cfg.as_k_max)
            extra = self.cfg.as_toxic_extra_ticks if mode == "join" else 0
            plan = plan_quote_as(bids, asks, pos, base_size_for(typical, self.cfg), sigma2, k, self.cfg,
                                 extra, reduce_only)
        else:
            entry = self.inv.entry(ex)
            hold_ok = (self.inv.age(ex, now) >= self.cfg.min_hold_s
                       or abs(pos) >= self.cfg.reduce_only_fraction * lcfg.max_inventory)
            plan = plan_quote(bids, asks, pos, sizing.size, floor, lcfg, mode,
                              reduce_only, risk=risk, entry=entry, hold_ok=hold_ok)

        # Race worst-case cap (scaled with the leg's size): shrink any side whose full fill would breach it.
        if plan.bid is not None:
            plan.bid_size = self.inv.max_size_within(legs, ex, "bid", plan.bid, plan.bid_size, lcfg.max_race_loss)
        if plan.ask is not None:
            plan.ask_size = self.inv.max_size_within(legs, ex, "ask", plan.ask, plan.ask_size, lcfg.max_race_loss)
        if mode == "join":
            plan.reason = f"{plan.reason}; join mode (toxic fills)"
        if reduce_only:
            plan.reason = f"{plan.reason}; reduce-only"
        return plan

    def capital_trim(self, desired: list[QuoteSpec]) -> list[QuoteSpec]:
        """Keep the cash committed by resting quotes under max_capital (NO buys cost 1 - price)."""
        def cost(d: QuoteSpec) -> float:
            if d.kind == "bid":
                return d.price * d.qty
            long = max(self.inv.pos.get(d.exchange_id, 0), 0)
            return (1 - d.price) * max(0, d.qty - long)
        total = sum(cost(d) for d in desired)
        if total <= self.cfg.max_capital or total == 0:
            return desired
        scale = self.cfg.max_capital / total
        return [QuoteSpec(d.exchange_id, d.kind, d.price, max(1, int(d.qty * scale))) for d in desired]

    async def force_cut(self, ex: str, now: float) -> None:
        """Cross the spread to halve an inventory stuck at the limit (same idea as the square-off)."""
        pos = self.inv.pos.get(ex, 0)
        qty = (abs(pos) + 1) // 2
        bids, asks = self.book_ex_own(ex)
        if qty == 0 or not bids or not asks:
            return
        kind = "ask" if pos > 0 else "bid"                      # sell to reduce long, buy to reduce short
        levels = bids if kind == "ask" else asks
        need, worst = qty, levels[0][0]
        for price, size in levels:
            worst = price
            need -= size
            if need <= 0:
                break
        self.ledger.event("force_cut", ex, f"{'sell' if kind == 'ask' else 'buy'} {qty} YES @ {worst}")
        if not self.live:
            self.record_fill(f"shadow-cut-{int(now)}", QuoteSpec(ex, kind, worst, qty), worst, qty, now, True)
            return
        await asyncio.to_thread(self.om.pull, ex)
        try:
            resp = await asyncio.to_thread(self.client.post, "/orders", {
                "idempotencyKey": f"mm-cut-{ex}-{int(now)}", "exchangeId": ex, "side": "yes",
                "action": "sell" if kind == "ask" else "buy", "quantity": qty,
                "price": round(worst, 3), "tournamentId": self.tournament["id"]})
            oid = str(resp.get("orderId"))
            self.om.known[oid] = QuoteSpec(ex, kind, worst, qty)
            self.ledger.order(time.time(), oid, self.om.known[oid])
            if resp.get("open"):
                await asyncio.to_thread(self.client.post, "/orders/cancel-all",
                                        {"exchangeId": ex, "tournamentId": self.tournament["id"]})
        except ApiError as exc:
            self.last_error = f"force cut {ex}: {exc}"
            self.reconcile_soon = True

    async def close_dust(self, ex: str, now: float) -> None:
        """Close a small leftover position at the touch if it costs <= dust_max_cost_ticks vs fair."""
        pos = self.inv.pos.get(ex, 0)
        bids, asks = self.book_ex_own(ex)
        if not pos or abs(pos) >= self.cfg.dust_shares or not bids or not asks:
            return
        fair = microprice(bids, asks)
        kind, price = ("ask", bids[0][0]) if pos > 0 else ("bid", asks[0][0])   # sell into bid / buy the ask
        cost_ticks = abs(fair - price) / self.cfg.tick if fair is not None else 99
        if cost_ticks > self.cfg.dust_max_cost_ticks + 1e-9:
            return
        qty = abs(pos)
        self.ledger.event("dust", ex, f"close {qty} ({'sell' if kind == 'ask' else 'buy'} YES @ {price}, "
                                      f"{cost_ticks:.1f} ticks from fair)")
        if not self.live:
            self.record_fill(f"shadow-dust-{int(now)}", QuoteSpec(ex, kind, price, qty), price, qty, now, True)
            return
        await asyncio.to_thread(self.om.pull, ex)
        try:
            resp = await asyncio.to_thread(self.client.post, "/orders", {
                "idempotencyKey": f"mm-dust-{ex}-{int(now)}", "exchangeId": ex, "side": "yes",
                "action": "sell" if kind == "ask" else "buy", "quantity": qty, "price": round(price, 3),
                "tournamentId": self.tournament["id"]})
            oid = str(resp.get("orderId"))
            self.om.known[oid] = QuoteSpec(ex, kind, price, qty)
            self.ledger.order(time.time(), oid, self.om.known[oid])
            if resp.get("open"):
                await asyncio.to_thread(self.client.post, "/orders/cancel-all",
                                        {"exchangeId": ex, "tournamentId": self.tournament["id"]})
            self.reconcile_soon = True
        except ApiError as exc:
            self.last_error = f"dust {ex}: {exc}"

    async def dust_loop(self) -> None:
        while True:
            await asyncio.sleep(self.cfg.dust_every_s)
            if self.status != "running" or not self.om:
                continue
            for ex, pos in list(self.inv.pos.items()):
                if pos and abs(pos) < self.cfg.dust_shares and ex in self.meta:
                    await self.close_dust(ex, time.time())

    async def stop_all(self, reason: str) -> None:
        if self.status == "stopped":
            return
        self.status, self.stop_reason = "stopped", reason
        log.error("STOP: %s", reason)
        self.ledger.event("stop", detail=reason)
        if self.om:
            # Direct, forced cancel: works even while a quote refresh is stuck in another thread.
            # The quoter cancels again after any in-flight refresh returns (see below).
            await asyncio.to_thread(self.om.cancel_everything, True)

    def guard_once(self, now: float) -> list[tuple[str, str]]:
        """Safety checks that must never wait on order calls. Returns actions to perform:
        ("stop", reason) or ("pull", exchange_id)."""
        actions: list[tuple[str, str]] = []
        if self.status != "running":
            return actions
        if self.cfg.kill_file.exists():
            return [("stop", "KILL file present")]
        mids = {ex: self.mid(ex) for ex in set(self.inv.pos) | set(self.selected)}
        pnl = self.inv.total_pnl(mids)
        if pnl <= -self.cfg.loss_stop:
            return [("stop", f"loss stop: P&L {pnl:.2f} <= -{self.cfg.loss_stop}")]
        for ex in self.selected:
            f = self.flag(ex)
            if now >= f["pulled_until"] and self.fast_move(ex, now):
                f["pulled_until"] = now + self.cfg.pull_cooldown_s
                actions.append(("pull", ex))
        return actions

    async def guardian(self) -> None:
        """KILL file, loss stop and fast-move pulls, every 0.5 s, independent of the quoter.
        A slow or stuck quote refresh can no longer delay an emergency stop."""
        while True:
            await asyncio.sleep(self.cfg.guard_every_s)
            if not self.om:
                continue
            for action, arg in self.guard_once(time.time()):
                if action == "stop":
                    await self.stop_all(arg)
                elif action == "pull":
                    self.ledger.event("pull", arg, "fast move")
                    if self.live:
                        try:
                            await asyncio.to_thread(self.client.post, "/orders/cancel-all",
                                                    {"exchangeId": arg, "tournamentId": self.tournament["id"]})
                            self.om.writes.append(time.time())
                        except ApiError as exc:
                            self.last_error = f"pull {arg}: {exc}"
                            self.om.unknown_state = True
                    self.om.drop_exchange(arg)

    async def quoter(self) -> None:
        while True:
            await asyncio.sleep(1.0)
            if not self.om:
                continue
            if self.status != "running":
                if self.live and (self.om.resting or self.om.unknown_state):
                    await asyncio.to_thread(self.om.cancel_everything, True)
                continue
            now = time.time()

            # A failed or timed-out order call may have left orders we don't know about.
            if self.om.unknown_state:
                self.ledger.event("cancel_all", detail="order state unknown after a failed call: clearing")
                await asyncio.to_thread(self.om.cancel_everything, True)
                # The failed batch may still have placed orders (and they may have filled):
                # claim them so their fills count as ours, then rebuild from the exchange.
                for oid, spec in await asyncio.to_thread(self.om.claim_failed_batches, time.time()):
                    self.ledger.order(time.time(), oid, spec)
                    self.ledger.event("claimed_order", spec.exchange_id,
                                      f"order {oid} from a failed batch: {spec.kind} {spec.qty} @ {spec.price}")
                self.attribute_pending(time.time())
                self.reconcile_soon = True
                continue
            if not self.selected:
                continue

            # Inventory stuck at the limit (or race loss cap) too long: cross to halve it.
            for ex in list(self.selected):
                f, pos = self.flag(ex), self.inv.pos.get(ex, 0)
                legs = self.group_legs.get(self.meta[ex]["group_id"], [ex])
                lcfg = self.leg_cfgs.get(ex, self.cfg)
                at_limit = abs(pos) >= lcfg.max_inventory or \
                    self.inv.race_worst(legs) < -lcfg.max_race_loss
                f["max_since"] = (f["max_since"] or now) if at_limit else None
                if at_limit and now - f["max_since"] >= self.cfg.force_cut_after_s:
                    f["max_since"] = None
                    await self.force_cut(ex, now)

            self.om.expire(now)
            desired: list[QuoteSpec] = []
            for ex in self.selected:
                plan = self.plan_leg(ex, now)
                self.plans[ex] = plan
                self.flag(ex)["reason"] = plan.reason
                if plan.bid is not None and plan.bid_size > 0:
                    desired.append(QuoteSpec(ex, "bid", plan.bid, plan.bid_size))
                if plan.ask is not None and plan.ask_size > 0:
                    desired.append(QuoteSpec(ex, "ask", plan.ask, plan.ask_size))
            desired = self.capital_trim(desired)

            # Only legs whose quotes changed are touched; safe quotes are left to rest.
            legs, place, urgent = self.om.plan_changes(desired, now, self.unsafe_legs())
            due = now - self.om.last_refresh >= self.cfg.min_refresh_s
            if not legs or not (urgent or due):
                continue
            probe_before = await self.cash_probe_before(place)
            placed = await asyncio.to_thread(self.om.apply, legs, place, now)
            for oid in placed:
                if oid in self.om.known:
                    self.ledger.order(time.time(), oid, self.om.known[oid])
            self.attribute_pending(time.time())

            # Things may have changed while the refresh was in flight.
            if self.status != "running":
                await asyncio.to_thread(self.om.cancel_everything, True)
                continue
            for ex in {r.spec.exchange_id for r in self.om.resting.values()}:
                if time.time() < self.flag(ex)["pulled_until"]:
                    await asyncio.to_thread(self.om.pull, ex)
            if probe_before is not None and placed and self.om.resting:
                await self.cash_probe_after(probe_before)
            for ex in legs:
                if ex in self.plans:
                    self.ledger.quote(now, ex, self.plans[ex], self.inv.pos.get(ex, 0),
                                      "join" if now < self.flag(ex)["join_until"] else "improve")
            self.ledger.commit()
            self.dirty = False

    def unsafe_legs(self) -> set[str]:
        """Legs with a resting quote now on the wrong side of fair value AND more aggressive than
        what we would quote today (so deliberate inventory skew does not count as unsafe)."""
        out: set[str] = set()
        if not self.om:
            return out
        for ex in {r.spec.exchange_id for r in self.om.resting.values()}:
            plan = self.plans.get(ex)
            if plan is None or plan.fair is None:
                continue
            q = self.om.quotes_for(ex)
            if "bid" in q:
                price = q["bid"].spec.price
                if price >= plan.fair - 1e-9 and (plan.bid is None or price > plan.bid + 1e-9):
                    out.add(ex)
            if "ask" in q:
                price = q["ask"].spec.price
                if price <= plan.fair + 1e-9 and (plan.ask is None or price < plan.ask - 1e-9):
                    out.add(ex)
        return out

    async def _balance(self) -> float | None:
        try:
            return float((await asyncio.to_thread(
                self.client.get, f"/tournaments/{self.tournament['slug']}")).get("myBalance") or 0)
        except ApiError:
            return None

    async def cash_probe_before(self, desired: list[QuoteSpec]) -> float | None:
        """Live only, once: balance just before the first quotes are placed."""
        if not self.live or self.cash_probe or not desired:
            return None
        before = await self._balance()
        if before is None:
            self.cash_probe = {"error": "could not read balance"}
        return before

    async def cash_probe_after(self, before: float) -> None:
        """Balance once the first quotes are CONFIRMED resting: did they reserve cash?"""
        fills_before = sum(self.inv.fills.values())
        await asyncio.sleep(self.cfg.cash_probe_delay_s)
        after = await self._balance()
        if after is None:
            self.cash_probe = {"error": "could not read balance"}
            return
        reserved = round(before - after, 2)
        resting = len(self.om.resting) if self.om else 0
        if sum(self.inv.fills.values()) != fills_before:
            verdict = "inconclusive (a fill changed the balance)"
        else:
            verdict = "resting quotes DO reserve cash" if reserved > 0.01 else "resting quotes do NOT reserve cash"
        self.cash_probe = {"before": before, "after": after, "reserved": reserved, "resting_quotes": resting,
                           "verdict": verdict}
        self.ledger.event("cash_probe", detail=f"{verdict}: balance {before} -> {after} with {resting} quotes resting")

    async def markout_loop(self) -> None:
        while True:
            await asyncio.sleep(1.0)
            now = time.time()
            if self.pending_fills:
                self.attribute_pending(now)
            for fill in self.markouts.update(now, self.mid):
                row = self.fill_rows.pop(id(fill), None)
                if row is not None:
                    self.ledger.markout(row, fill.get("m30"), fill.get("m60"))
            for ex in self.selected:
                f = self.flag(ex)
                s = self.markouts.leg_stats(ex, now, self.cfg.toxic_window_s)
                if s["recent_losers"] >= self.cfg.toxic_fills_to_join and now >= f["join_until"]:
                    f["join_until"] = now + self.cfg.join_mode_s
                    self.ledger.event("join_mode", ex, f"{s['recent_losers']} losing fills in 10 min")
                avg = s.get("avg_m60")
                if s["count"] >= self.cfg.min_fills_to_judge and avg is not None and avg < 0 and not f["dropped"]:
                    f["dropped"] = True
                    self.ledger.event("dropped", ex, f"avg 60 s markout {avg:.4f} after {s['count']} fills")
            self.ledger.commit()

    def _sync_fills(self, legs: set[str], epoch: float) -> int:
        """Runs in a worker thread: its own SQLite connection (the main one belongs to the loop thread)."""
        ledger = Ledger(self.cfg.db_path)
        try:
            return sync_fills(self.client, self.tournament["slug"], ledger, legs, epoch)
        finally:
            ledger.conn.close()

    async def rebuild_books(self) -> Books:
        """Our inventory + cash from the exchange's fill history (authoritative)."""
        epoch = iso_to_ts(self.cfg.mm_epoch)
        legs = self.ledger.quoted_exchanges() | set(self.ledger.order_anchors())
        await asyncio.to_thread(self._sync_fills, legs, epoch)
        fills = self.ledger.cached_fills(epoch)
        order_ids = self.ledger.order_ids() | (set(self.om.known) if self.om else set())
        legacy_until = self.ledger.first_order_ts() or time.time()
        kinds = self.ledger.kinds()
        if self.om:
            kinds.update({oid: spec.kind for oid, spec in self.om.known.items()})
        foreign = foreign_order_ids(self.cfg.foreign_ledgers) - order_ids
        args = (fills, order_ids, self.ledger.quoted_exchanges(), epoch, legacy_until)
        extra = {"foreign": foreign, "anchors": self.ledger.order_anchors(),
                 "orphan_window_s": self.cfg.orphan_window_s}
        books, unknown = rebuild(*args, kinds, **extra)
        if unknown:
            # Orders placed before ids were saved: look up their direction once and cache it.
            for oid in unknown:
                try:
                    order = await asyncio.to_thread(self.client.get, f"/orders/{oid}")
                except ApiError as exc:
                    self.last_error = f"order lookup {oid}: {exc}"
                    continue
                kind = kind_from_order(str(order.get("action")), str(order.get("side")))
                self.ledger.add_kind(oid, kind, str(order.get("action")), str(order.get("side")))
                kinds[oid] = kind
            books, unknown = rebuild(*args, kinds, **extra)
        self.books_rebuilt, self.rebuilt_at = books, time.time()
        return books

    def apply_books(self, books: Books, log_diffs: bool = True) -> None:
        """Make our inventory and cash match the rebuilt books (fills missed live are added here)."""
        for ex in set(books.pos) | set(books.yes_cash) | set(self.inv.pos) | set(self.inv.cash):
            pos, cash = books.pos.get(ex, 0), round(books.yes_cash.get(ex, 0.0), 6)
            old_pos, old_cash = self.inv.pos.get(ex, 0), round(self.inv.cash.get(ex, 0.0), 6)
            if pos != old_pos or abs(cash - old_cash) > 1e-6:
                if log_diffs:
                    self.ledger.event("rebuild", ex, f"live {old_pos:+d} / cash {old_cash:+.3f} -> "
                                                     f"exchange fills {pos:+d} / cash {cash:+.3f}")
                self.inv.pos[ex], self.inv.cash[ex] = pos, cash
            self.inv.lots[ex] = [list(lot) for lot in books.lots.get(ex, [])]
            self.inv.fills[ex] = max(self.inv.fills.get(ex, 0), books.fills.get(ex, 0))

    async def reconciler(self) -> None:
        last = time.time()
        while True:
            await asyncio.sleep(5)
            if not self.live or (time.time() - last < self.cfg.rebuild_every_s and not self.reconcile_soon):
                continue
            last = time.time()
            if self.om and self.om.in_flight:
                continue                      # wait until a batch lands, so its ids are known
            try:
                books = await self.rebuild_books()
            except ApiError as exc:
                self.last_error = f"rebuild: {exc}"
                continue
            self.apply_books(books)
            self.reconcile_soon = False

    async def token_refresher(self) -> None:
        while True:
            await asyncio.sleep(30)
            expires = parse_at(self.token.get("expiresAt"))
            if not expires or (expires - datetime.now(timezone.utc)).total_seconds() > 900:
                continue
            try:
                self.token = await asyncio.to_thread(self.client.post, "/realtime/token")
            except ApiError as exc:
                self.last_error = f"token: {exc}"
                continue
            for conn in self.connections:
                await conn.refresh_token(self.token["token"])
            self.enqueue_resync(self.market_exchange)

    def state(self) -> dict:
        now = time.time()
        mids = {ex: self.mid(ex) for ex in set(self.inv.pos) | set(self.selected)}
        total = self.inv.total_pnl(mids)
        spread = self.inv.total_spread_pnl()
        legs = []
        for ex in self.selected + [e for e in self.inv.pos if e not in self.selected and self.inv.pos[e]]:
            m, plan, f = self.meta.get(ex, {}), self.plans.get(ex) or QuotePlan(), self.flag(ex)
            resting = self.om.quotes_for(ex) if self.om else {}
            ms = self.markouts.leg_stats(ex, now, self.cfg.toxic_window_s)
            group_legs = self.group_legs.get(m.get("group_id"), [ex])
            st = self.stats.get(ex)
            legs.append({
                "exchange_id": ex, "market_id": m.get("market_id"), "race": m.get("race"), "party": m.get("party"),
                "selected": ex in self.scores, "score": self.scores.get(ex),
                "best_bid": plan.best_bid, "best_ask": plan.best_ask, "fair": plan.fair,
                "bid": resting["bid"].spec.price if "bid" in resting else None,
                "bid_size": resting["bid"].remaining if "bid" in resting else 0,
                "ask": resting["ask"].spec.price if "ask" in resting else None,
                "ask_size": resting["ask"].remaining if "ask" in resting else 0,
                "planned": {"bid": plan.bid, "bid_size": plan.bid_size, "ask": plan.ask, "ask_size": plan.ask_size},
                "width_ticks": plan.width_ticks, "floor_ticks": plan.floor_ticks, "skew_ticks": plan.skew_ticks,
                "model": self.cfg.quote_model, "reservation": plan.reservation,
                "fn": ({"sigma": round(self.fn_models[ex]["params"].sigma, 3), "A": round(self.fn_models[ex]["params"].A),
                        "k": round(self.fn_models[ex]["params"].k), "solved_at": self.fn_models[ex]["solved_at"],
                        "trades": self.fn_models[ex]["trades"]} if "params" in self.fn_models.get(ex, {}) else None),
                "risk": {"bid_back": self.risks[ex].bid_back, "ask_back": self.risks[ex].ask_back,
                         "reasons": self.risks[ex].reasons} if ex in self.risks else None,
                "entry": round(self.inv.entry(ex), 4) if self.inv.entry(ex) is not None else None,
                "sizing": {"size": self.sizings[ex].size, "mult": self.sizings[ex].mult,
                           "risk_mult": self.sizings[ex].risk_mult, "reason": self.sizings[ex].reason}
                          if ex in self.sizings else None,
                "age_s": round(self.inv.age(ex, now)) if self.inv.pos.get(ex) else None,
                "as_half_spread_ticks": plan.as_half_spread_ticks, "as_k": plan.k,
                "as_sigma_ticks_30m": (round(math.sqrt(plan.sigma2 * self.cfg.as_horizon_s) / self.cfg.tick, 2)
                                       if plan.sigma2 else None),
                "vol_ticks": round(st.volatility_ticks(now, self.cfg.vol_window_s, self.cfg.tick), 2) if st else None,
                "pos": self.inv.pos.get(ex, 0),
                "max_inventory": self.leg_cfgs.get(ex, self.cfg).max_inventory,
                "pnl": round(self.inv.leg_pnl(ex, mids.get(ex)), 4),
                "spread_pnl": round(self.inv.spread_pnl.get(ex, 0.0), 4),
                "race_worst": round(self.inv.race_worst(group_legs), 4),
                "fills": self.inv.fills.get(ex, 0),
                "markout30": ms.get("avg_m30"), "markout60": ms.get("avg_m60"),
                "mode": "join" if now < f["join_until"] else "improve",
                "flags": [k for k, v in (("pulled", now < f["pulled_until"]), ("dropped", f["dropped"]),
                                         ("reduce-only", "reduce-only" in (plan.reason or "")),
                                         ("stale", "stale" in (plan.reason or ""))) if v],
                "reason": plan.reason,
            })
        fills = [{"ts": f["ts"], "exchange_id": f["exchange_id"], "race": self.meta.get(f["exchange_id"], {}).get("race"),
                  "party": self.meta.get(f["exchange_id"], {}).get("party"), "kind": f["kind"], "price": f["price"],
                  "qty": f["qty"], "m30": f.get("m30"), "m60": f.get("m60")}
                 for f in (self.markouts.done + self.markouts.pending)]
        fills.sort(key=lambda f: f["ts"], reverse=True)
        return {
            "updated_at": now, "started_at": self.started, "mode": "live" if self.live else "shadow",
            "status": self.status, "stop_reason": self.stop_reason, "tournament": self.tournament.get("slug"),
            "pnl": {"total": round(total, 4), "spread": round(spread, 4), "inventory": round(total - spread, 4),
                    "loss_stop": -self.cfg.loss_stop},
            "gross_inventory": sum(abs(p) for p in self.inv.pos.values()),
            "fills_total": sum(self.inv.fills.values()),
            "writes_last_min": self.om.writes_last_minute(now) if self.om else 0,
            "refreshes": self.om.refreshes if self.om else 0,
            "last_refresh_at": self.om.last_refresh if self.om else None,
            "order_errors": self.om.errors if self.om else 0,
            "last_error": self.last_error or (self.om.last_error if self.om else ""),
            "excluded_races": len(self.excluded_groups),
            "sockets": [{"index": c.index, "connected": c.connected, "joined": len(c.joined),
                         "channels": len(c.channels)} for c in self.connections],
            "cash_probe": self.cash_probe,
            "accounting": {
                "owned": {ex: p for ex, p in self.inv.pos.items() if p},
                "yes_cash": round(sum(self.inv.cash.values()), 4),
                "platform_cash": round(sum(self.inv.cash.get(ex, 0.0) + min(0, self.inv.pos.get(ex, 0))
                                           for ex in set(self.inv.pos) | set(self.inv.cash)), 4),
                "rebuilt_at": self.rebuilt_at,
                "rebuilt_fills": len(self.books_rebuilt.fill_ids) if self.books_rebuilt else 0,
                "pending_fills": len(self.pending_fills),
                "since": self.cfg.mm_epoch,
                "realized": round(self.books_rebuilt.total_realized(), 4) if self.books_rebuilt else None,
                "unrealized": round(self.books_rebuilt.unrealized(mids), 4) if self.books_rebuilt else None,
            },
            "legs": legs,
            "history": {ex: list(h) for ex, h in self.history.items() if ex in {l["exchange_id"] for l in legs}},
            "recent_fills": fills[:40],
            "events": list(reversed(self.ledger.recent_events))[:30],
            "config": {k: getattr(self.cfg, k) for k in (
                "quote_model", "as_gamma", "as_lot_shares", "as_horizon_s", "as_max_cross_ticks",
                "fn_gamma", "fn_gamma_T", "fn_delta", "fn_Q",
                "max_markets", "max_quote_size", "max_inventory", "max_race_loss", "loss_stop",
                "min_width_ticks", "vol_k", "quote_expiry_s", "min_refresh_s")},
        }

    async def state_writer(self) -> None:
        last_hist = 0.0
        while True:
            await asyncio.sleep(2.0)
            now = time.time()
            if now - last_hist >= self.cfg.history_every_s:
                last_hist = now
                for ex in set(self.selected) | {e for e, p in self.inv.pos.items() if p}:
                    plan = self.plans.get(ex)
                    resting = self.om.quotes_for(ex) if self.om else {}
                    h = self.history.setdefault(ex, deque(maxlen=self.cfg.history_points))
                    h.append({"t": now, "bb": plan.best_bid if plan else None, "ba": plan.best_ask if plan else None,
                              "fair": plan.fair if plan else None,
                              "qb": resting["bid"].spec.price if "bid" in resting else None,
                              "qa": resting["ask"].spec.price if "ask" in resting else None,
                              "pos": self.inv.pos.get(ex, 0)})
                mids = {ex: self.mid(ex) for ex in set(self.inv.pos)}
                self.ledger.pnl(now, self.inv.total_pnl(mids), self.inv.total_spread_pnl(),
                                sum(abs(p) for p in self.inv.pos.values()))
            try:
                write_state(self.cfg.state_path, self.state())
            except Exception as exc:  # never let the dashboard file stop trading
                self.last_error = f"state: {exc}"

    # ---- Feil & Nendel model: calibrate + solve per market (mm/optimal.py) -----------------

    def _fn_fit(self, ex: str, end_ts: float) -> None:
        """Blocking (runs in a thread): fit sigma / A / k from this market's data and solve the HJB."""
        cfg, now = self.cfg, time.time()
        iso = lambda ts: datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        tid = str(self.tournament["id"])
        candles = self.client.get(f"/exchanges/{ex}/price-history", {"tournamentId": tid, "resolution": "1h",
                                                                    "from": iso(now - cfg.fn_candle_days * 86400)})
        closes = [float(c["close"]) for c in candles.get("candles") or [] if c.get("close") is not None]
        trades, cursor = [], None
        for _ in range(5):
            params = {"tournamentId": tid, "from": iso(now - cfg.fn_trade_hours * 3600), "limit": 200}
            if cursor:
                params["cursor"] = cursor
            page = self.client.get(f"/exchanges/{ex}/trades", params)
            trades += [(iso_to_ts(t["createdAt"]), float(t["price"]), float(t.get("size") or 0)) for t in page.get("data") or []]
            cursor = (page.get("pagination") or {}).get("nextCursor")
            if not cursor or not (page.get("pagination") or {}).get("hasMore"):
                break
        bids, asks = self.book_ex_own(ex)
        p_now = microprice(bids, asks) or (closes[-1] if closes else 0.5)
        base = FNParams(sigma=1.0, A=1.0, k=35.0, nu=cfg.fn_nu, gamma=cfg.fn_gamma, gamma_T=cfg.fn_gamma_T,
                        Q=cfg.fn_Q, delta=cfg.fn_delta)
        prm = fn_calibrate(closes, sorted(trades), p_now, (end_ts - now) / 86400, base)
        sol = fn_solve(prm, n_p=cfg.fn_grid_p, n_t=cfg.fn_grid_t)
        self.fn_models[ex] = {"sol": sol, "params": prm, "solved_at": now, "end_ts": end_ts,
                              "candles": len(closes), "trades": len(trades), "solve_s": round(time.time() - now, 1)}

    async def fn_calibrator(self) -> None:
        if self.cfg.quote_model != "fn":
            return
        end_ts = iso_to_ts(self.tournament.get("endDate")) or time.time() + 30 * 86400
        while True:
            now = time.time()
            legs = list(dict.fromkeys(list(self.selected) + [ex for ex, q in self.inv.pos.items() if q]))
            due = [ex for ex in legs if now - self.fn_models.get(ex, {}).get("solved_at", 0) >= self.cfg.fn_recalib_s]
            for ex in due[:1]:                     # one market per pass: each fit costs a few reads and a solve
                try:
                    await asyncio.to_thread(self._fn_fit, ex, end_ts)
                    m = self.fn_models[ex]
                    self.ledger.event("fn_model", ex, f"sigma {m['params'].sigma:.2f} A {m['params'].A:.0f} "
                                                      f"k {m['params'].k:.0f} ({m['candles']} candles, {m['trades']} trades, "
                                                      f"solved in {m['solve_s']} s)")
                except Exception as exc:          # keep quoting the others; retry this one later
                    log.warning("optimal-model fit for %s failed: %s", ex, exc)
                    self.fn_models[ex] = {"error": str(exc)[:120], "solved_at": now - self.cfg.fn_recalib_s + 300}
            await asyncio.sleep(5 if due else 30)

    async def run(self) -> None:
        await self.setup()
        tasks = [asyncio.create_task(c.run()) for c in self.connections]
        tasks += [asyncio.create_task(t()) for t in (
            self.resync_worker, self.selector, self.guardian, self.quoter, self.markout_loop, self.dust_loop,
            self.reconciler, self.token_refresher, self.state_writer, self.fn_calibrator)]
        try:
            await asyncio.gather(*tasks)
        finally:
            # Blocking on purpose: this must run even while the loop is being cancelled.
            # A batch still being placed can create quotes after a cancel, so sweep until clean.
            if self.om and self.live:
                left = self.om.shutdown_sweep()
                self.ledger.event("shutdown_sweep", detail="0 open orders" if left == 0 else f"{left} still open")
            elif self.om:
                self.om.resting = {}
            self.status = "stopped" if self.status != "stopped" else self.status
            self.ledger.event("exit", detail=self.stop_reason or "process exit")
            self.ledger.commit()
            try:
                write_state(self.cfg.state_path, self.state())
            except Exception:
                pass
            for conn in self.connections:
                conn.stop()
            for task in tasks:
                task.cancel()
