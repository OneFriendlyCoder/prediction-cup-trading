"""Main loop.

  every 30 min : discover groups (races with one binary market per party)
  every cycle  : cash -> quotes for every leg (3 bulk reads) -> screen top-of-book edges
                 -> full books only for candidates -> detect + size -> risk -> trade -> repair
"""
from __future__ import annotations

import json
import logging
import signal
import sqlite3
import time
from dataclasses import dataclass
from typing import Callable

from . import unwind
from .books import fetch_exchange_book
from .books import fetch_group_book, fetch_quotes
from .client import ApiError
from .config import Config
from .detector import best, detect, top_of_book_edges
from .executor import ExecutionOutcome, Executor
from .groups import discover_groups
from .ledger import Ledger
from .models import EPS, ArbGroup, Opportunity, Quote
from .risk import RiskState, max_spend, pre_trade_check

log = logging.getLogger(__name__)


def resolve_tournament(client, slug: str | None) -> dict:
    if slug:
        return client.get(f"/tournaments/{slug}")
    rows = client.get("/tournaments", {"limit": 100}).get("data") or []
    if len(rows) == 1:
        return rows[0]
    cup = [row for row in rows if "predictions cup" in str(row.get("name") or "").lower()]
    if len(cup) == 1:
        return cup[0]
    names = ", ".join(f"{row.get('slug')} ({row.get('name')})" for row in rows) or "none"
    raise SystemExit(f"Could not pick a tournament. Pass --tournament with one of: {names}")


@dataclass
class ScanResult:
    group: ArbGroup
    available: Opportunity
    sized: Opportunity | None
    decision: str          # paper | skip | execute
    reason: str | None
    outcome: ExecutionOutcome | None = None


class Engine:
    def __init__(
        self,
        cfg: Config,
        client,
        ledger: Ledger,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.cfg = cfg
        self.client = client
        self.ledger = ledger
        self.clock = clock
        self.sleep = sleep
        self.state = RiskState()
        self.groups: list[ArbGroup] = []
        self.groups_at = float("-inf")
        self.tournament: dict = {}
        self.executor: Executor | None = None
        self.last_quotes: dict[str, Quote] = {}
        self._open_exchanges: set[str] | None = None
        self.stop_requested = False
        self.unwind_only = False          # --unwind-only: never buy new sets, only unwind
        self.last_unwind_at = float("-inf")

    def request_stop(self, signum=None, frame=None) -> None:
        """Graceful stop: finish any trade in progress, then exit before the next one."""
        if not self.stop_requested:
            log.info("stop requested; finishing current work")
        self.stop_requested = True

    @property
    def tournament_id(self) -> str:
        return str(self.tournament["id"])

    @property
    def tournament_slug(self) -> str:
        return str(self.tournament["slug"])

    def setup(self) -> None:
        self.tournament = resolve_tournament(self.client, self.cfg.tournament_slug)
        log.info("tournament: %s (%s) id=%s", self.tournament.get("name"),
                 self.tournament_slug, self.tournament_id)
        self.executor = Executor(
            self.client,
            self.cfg,
            self.tournament_id,
            self.ledger,
            book_fetcher=self.fetch_book,
            cash_getter=self.refresh_cash,
            sleep=self.sleep,
        )

    def group_by_id(self, group_id: str) -> ArbGroup:
        return next(group for group in self.groups if group.group_id == group_id)

    def fetch_book(self, group_id: str):
        return fetch_group_book(
            self.client, self.group_by_id(group_id), self.tournament_id, self.cfg.book_depth
        )

    def refresh_cash(self) -> float:
        payload = self.client.get(f"/tournaments/{self.tournament_slug}")
        self.state.cash = float(payload.get("myBalance") or 0.0)
        return self.state.cash

    def refresh_groups(self) -> None:
        groups, skipped = discover_groups(self.client, self.cfg, self.tournament_id)
        self.groups = groups
        self.groups_at = self.clock()
        log.info("groups: %d tradable races, %d markets/groups skipped", len(groups), len(skipped))

    def open_exchanges(self) -> set[str]:
        """Exchanges where we have resting orders (one read per cycle, refreshed after trades)."""
        if self._open_exchanges is None:
            payload = self.client.get(
                "/orders", {"status": "open", "tournamentId": self.tournament_id, "limit": 200}
            )
            self._open_exchanges = {str(order.get("exchangeId")) for order in payload.get("data") or []}
        return self._open_exchanges

    def candidates(self, quotes: dict[str, Quote]) -> list[ArbGroup]:
        """Groups whose best prices already show at least min_edge (depth can only lower it)."""
        chosen = []
        try:
            unwound = set(json.loads(self.cfg.unwound_file.read_text()))
        except (FileNotFoundError, ValueError):
            unwound = set()
        for group in self.groups:
            if group.group_id in unwound:
                continue
            edges = top_of_book_edges(group, quotes)
            if any(edge is not None and edge >= self.cfg.min_edge - EPS for edge in edges.values()):
                chosen.append(group)
        return chosen

    def scan_once(self, live: bool) -> list[ScanResult]:
        if self.executor is None:
            self.setup()
        assert self.executor is not None
        if self.clock() - self.groups_at >= self.cfg.group_refresh_seconds:
            self.refresh_groups()
        self.refresh_cash()
        self._open_exchanges = None

        all_legs = [exchange_id for group in self.groups for exchange_id in group.exchange_ids]
        self.last_quotes = fetch_quotes(self.client, all_legs, self.tournament_id)
        if (live and self.cfg.unwind_enabled and not self.cfg.kill_file.exists()
                and self.clock() - self.last_unwind_at >= self.cfg.unwind_every_seconds):
            self.last_unwind_at = self.clock()
            try:
                self.auto_unwind()
            except ApiError as exc:
                log.warning("auto-unwind check failed: %s", exc)
        if self.unwind_only:
            return []
        candidates = self.candidates(self.last_quotes)
        log.debug("cycle: %d groups, %d candidates", len(self.groups), len(candidates))

        results: list[ScanResult] = []
        for group in candidates:
            if self.stop_requested:
                break
            try:
                book = fetch_group_book(self.client, group, self.tournament_id, self.cfg.book_depth)
            except ApiError as exc:
                log.warning("books for %s failed: %s", group.group_id, exc)
                continue

            available = best(detect(book, group, self.cfg.min_edge, self.cfg.depth_fraction))
            if available is None:
                continue
            sized = best(
                detect(
                    book,
                    group,
                    self.cfg.min_edge,
                    self.cfg.depth_fraction,
                    max_qty=self.cfg.max_sets_or_none,
                    max_cost=max_spend(self.cfg, self.state.cash),
                )
            )

            kill_active = self.cfg.kill_file.exists()
            if sized is None:
                reason: str | None = "spend limit too small for one set"
            else:
                reason = pre_trade_check(sized, self.cfg, self.state, self.clock(), kill_active)
            if reason is None and not live:
                reason = "paper mode"
            if reason is None:
                try:
                    if self.open_exchanges() & set(group.exchange_ids):
                        reason = "own resting orders on a leg (self-trade risk)"
                except ApiError as exc:
                    reason = f"open-order check failed: {exc}"

            decision = "execute" if reason is None else ("paper" if reason == "paper mode" else "skip")
            opportunity_id = self.ledger.record_opportunity(
                group.label, available, sized, decision, reason, self.clock()
            )
            self._log_opportunity(group, available, sized, decision, reason)
            result = ScanResult(group, available, sized, decision, reason)

            if decision == "execute" and sized is not None:
                self.state.last_trade_at[group.group_id] = self.clock()
                try:
                    outcome = self.executor.execute(opportunity_id, sized)
                except Exception as exc:  # never re-trade a group whose state is unknown
                    log.exception("execution crashed for %s", group.group_id)
                    self.state.blocked[group.group_id] = f"execution crashed: {exc}"
                    self._open_exchanges = None
                    results.append(result)
                    continue
                result.outcome = outcome
                if outcome.needs_attention:
                    self.state.blocked[group.group_id] = outcome.detail
                self._open_exchanges = None
                self.refresh_cash()
            results.append(result)
        return results

    def auto_unwind(self) -> list[dict]:
        """Sell complete sets wherever the bids pay clearly more than holding them to settlement."""
        cfg = self.cfg
        markets = {leg.exchange_id: {"group_id": g.group_id, "party": leg.party, "race": g.label}
                   for g in self.groups for leg in g.legs}
        rows = self.client.get(f"/tournaments/{self.tournament_slug}/portfolio/positions").get("positions") or []
        sets = unwind.arb_set_legs(rows, markets, unwind.vb_live_positions(cfg.vb_db), unwind.mm_owned(cfg.mm_state))
        ranked = []
        for g in sets.values():
            bid = unwind.top_set_bid(g, self.last_quotes)
            payout = len(g["legs"]) - 1
            if bid is not None and bid >= payout + cfg.unwind_min_premium - EPS and g["group_id"] not in self.state.blocked:
                ranked.append((bid - payout, g))
        ranked.sort(key=lambda x: -x[0])
        done = []
        for _, g in ranked[: cfg.unwind_max_per_cycle]:
            if self.stop_requested:
                break
            try:
                if self.open_exchanges() & {l["exchange_id"] for l in g["legs"]}:
                    log.info("UNWIND %s skipped: own resting orders on a leg", g["race"][:40])
                    continue
            except ApiError as exc:
                log.warning("UNWIND %s skipped: open-order check failed: %s", g["race"][:40], exc)
                continue
            books = {l["exchange_id"]: fetch_exchange_book(self.client, l["exchange_id"], self.tournament_id,
                                                           cfg.book_depth) for l in g["legs"]}
            p, why = unwind.auto_plan(g["legs"], books, g["sets"], cfg.unwind_min_premium,
                                      cfg.depth_fraction, cfg.unwind_min_gain)
            if p is None:
                log.info("UNWIND %s | %d sets | skip (%s)", g["race"][:40], g["sets"], why)
                continue
            log.info("UNWIND %s | %d sets held | %s", g["race"][:40], g["sets"], why)
            result = unwind.execute(self.client, self.tournament_id, p)
            try:
                gain = unwind.record_unwind(cfg.db_path, g["group_id"], g["race"], p, result, "auto-unwind")
            except sqlite3.Error as exc:     # orders already sent: log everything, keep running
                log.error("UNWIND %s EXECUTED but not recorded (%s): %s", g["race"][:40], exc,
                          json.dumps({"plan": p, "result": result}, default=str))
                gain = 0.0
            log.info("UNWIND %s | %s | %+.2f vs holding", g["race"][:40], result.get("message"), gain)
            if not result.get("ok") and result.get("orders"):
                self.state.blocked[g["group_id"]] = f"auto-unwind incomplete: {result.get('message')}"
            self._open_exchanges = None
            self.refresh_cash()
            done.append({**result, "race": g["race"], "gain": gain})
        return done

    def run(self, live: bool, once: bool = False) -> None:
        signal.signal(signal.SIGTERM, self.request_stop)
        signal.signal(signal.SIGINT, self.request_stop)
        self.setup()
        log.info("starting %s loop (poll every %.0fs)", "LIVE" if live else "PAPER", self.cfg.poll_seconds)
        while True:
            started = self.clock()
            try:
                self.scan_once(live)
            except ApiError as exc:
                log.error("cycle failed: %s", exc)
            except Exception:
                log.exception("cycle crashed; continuing")
            if once or self.stop_requested:
                log.info("engine stopped")
                return
            deadline = started + self.cfg.poll_seconds
            while not self.stop_requested and self.clock() < deadline:
                self.sleep(min(1.0, max(0.0, deadline - self.clock())))
            if self.stop_requested:
                log.info("engine stopped")
                return

    def _log_opportunity(self, group, available, sized, decision, reason) -> None:
        sized_text = (
            f"sized {sized.qty} sets cost {sized.total_cost:.2f} profit {sized.profit:+.2f}"
            if sized else "sized 0"
        )
        log.info(
            "ARB %s | %s | available %d sets edge(last) %.3f profit %+.2f | %s -> %s%s",
            group.label[:40],
            available.kind,
            available.qty,
            available.marginal_edge,
            available.profit,
            sized_text,
            decision,
            f" ({reason})" if reason else "",
        )
