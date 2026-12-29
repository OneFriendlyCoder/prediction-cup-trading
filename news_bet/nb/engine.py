"""News-bet loop.

Every tick (query_every_s): one news search, rotating over every race's query plus broad ones.
Every quotes_every_s: our best bid/ask for all legs (3 reads), price history, exits.
New story -> matched to races -> Nemotron verdict -> rule checks -> size -> order (shadow: simulated).
Orders are immediate-or-cancel: a news trade never rests.
"""
from __future__ import annotations

import json
import logging
import signal
import time
import uuid
from collections import deque
from dataclasses import replace
from datetime import datetime

from arb.books import fetch_exchange_book, fetch_quotes
from arb.client import ApiClient, ApiError
from arb.detector import buy_ladder
from arb.engine import resolve_tournament
from arb.executor import side_price_from_fill
from arb.unwind import mm_owned

from . import llm, news
from .ledger import Ledger
from .races import load_races
from .strategy import confirm_spike, detect_spike, exit_reason, fade_signal, lean, signals, size

log = logging.getLogger(__name__)
BROAD = ["midterm elections 2026 poll", "Senate race poll 2026", "governor race poll 2026",
         "House race poll 2026", "candidate drops out 2026 race", "2026 election scandal candidate"]


class Engine:
    def __init__(self, cfg, live: bool, client=None):
        self.cfg, self.live, self.mode = cfg, live, ("live" if live else "shadow")
        self.client = client or ApiClient(cfg.base_url, cfg.api_key, reads_per_minute=cfg.reads_per_minute,
                                          writes_per_minute=cfg.writes_per_minute)
        self.ledger = Ledger(cfg.db_path)
        self.stop = False
        self.races, self.leg_by_ex, self.queries = [], {}, []
        self.quotes, self.hist = {}, {}            # exchange -> Quote; exchange -> deque[(ts, bid, ask)]
        self.quotes_at = 0.0
        self.acct = {"cash": 0.0, "bankroll": 0.0, "pos": {}}
        self.seen: set[str] = set()
        self.qi = 0
        self.started = time.time()
        self.stats = {"searches": 0, "stories": 0, "analyzed": 0, "signals": 0, "errors": 0,
                      "spikes": 0, "fades": 0}
        self.fade_at: dict[str, float] = {}      # exchange -> last spike checked (cooldown)
        # fades: smaller caps, quicker exits; same code paths with different limits
        self.fade_cfg = replace(cfg, max_per_trade=cfg.fade_max_per_trade, max_per_race=cfg.fade_max_per_race,
                                max_open=cfg.fade_max_open, stop_loss=cfg.fade_stop, target_band=0.005,
                                stable_window_min=cfg.fade_stable_min, max_hold_h=cfg.fade_max_hold_h)
        self.last_error: str | None = None

    # ---- setup ----------------------------------------------------------------------

    def setup(self) -> None:
        self.tournament = resolve_tournament(self.client, self.cfg.tournament_slug)
        self.races = load_races(self.client, str(self.tournament["id"]), self.cfg.details_cache)
        self.leg_by_ex = {l["exchange_id"]: (r, l) for r in self.races for l in r.legs}
        self.queries = BROAD + [r.query for r in self.races]
        self.seen = self.ledger.seen()
        self.ledger.event("start", f"{self.mode}: {len(self.races)} races, {len(self.queries)} queries")
        log.info("%s: %d races, %d news queries", self.mode, len(self.races), len(self.queries))

    # ---- market data ----------------------------------------------------------------

    def refresh_quotes(self) -> None:
        tid = str(self.tournament["id"])
        self.quotes = fetch_quotes(self.client, list(self.leg_by_ex), tid)
        now = time.time()
        for ex, q in self.quotes.items():
            h = self.hist.setdefault(ex, deque())
            h.append((now, q.bid, q.ask))
            while h and h[0][0] < now - 3 * 3600:
                h.popleft()
        slug = self.tournament["slug"]
        tour = self.client.get(f"/tournaments/{slug}")
        pos = self.client.get(f"/tournaments/{slug}/portfolio/positions")
        cash = float(tour.get("myBalance") or 0)
        self.acct = {"cash": cash, "bankroll": cash + float((pos.get("summary") or {}).get("totalMarketValue") or 0),
                     "pos": {str(r["exchangeId"]): int(round(float(r["quantity"]))) for r in pos.get("positions") or []}}
        self.quotes_at = now

    @staticmethod
    def mid(bid, ask):
        return (bid + ask) / 2 if bid is not None and ask is not None else None

    def mid_at(self, ex: str, ts: float | None):
        """Our YES mid at (or just before) ts, from the price history we keep."""
        if ts is None:
            return None
        before = [(t, b, a) for t, b, a in self.hist.get(ex, ()) if t <= ts]
        return self.mid(before[-1][1], before[-1][2]) if before else None

    def side_bid(self, ex: str, side: str):
        q = self.quotes.get(ex)
        if not q:
            return None
        return q.bid if side == "yes" else (1 - q.ask if q.ask is not None else None)

    # ---- orders ---------------------------------------------------------------------

    def order(self, ex: str, side: str, action: str, qty: int, limit: float) -> tuple[int, float | None, str]:
        """Immediate-or-cancel. Returns (filled, side-relative avg price, order id)."""
        if not self.live:                          # shadow: walk the live book (buys) / take the bid (sells)
            if action == "sell":
                return qty, limit, f"shadow-{uuid.uuid4().hex[:10]}"
            book = fetch_exchange_book(self.client, ex, str(self.tournament["id"]), 20)
            filled, cash = 0, 0.0
            for lvl in buy_ladder(book, side):
                if filled >= qty or lvl.price > limit + 1e-9:
                    break
                take = min(int(lvl.qty), qty - filled)
                filled, cash = filled + take, cash + take * lvl.price
            return filled, (cash / filled if filled else None), f"shadow-{uuid.uuid4().hex[:10]}"
        resp = self.client.post("/orders", {"idempotencyKey": f"nb-{uuid.uuid4()}", "exchangeId": ex, "side": side,
                                            "action": action, "quantity": qty, "price": round(limit, 3),
                                            "tournamentId": str(self.tournament["id"])})
        oid = str(resp.get("orderId"))
        filled = int(round(abs(float(resp.get("quantityTraded") or 0))))
        avg = abs(float(resp.get("totalCost") or 0)) / filled if filled else None
        if resp.get("open"):
            try:
                self.client.delete(f"/orders/{oid}")
            except ApiError as exc:
                log.info("cancel %s: %s", oid, exc)
            rep = self.client.get(f"/orders/{oid}/fills", {"limit": 1})
            filled = int(round(abs(float(rep.get("totalQuantityFilled") or 0))))
            avg = side_price_from_fill(side, rep.get("avgFillPrice"), limit) if filled else None
        return filled, avg, oid

    # ---- exits ----------------------------------------------------------------------

    def manage_exits(self, paused: bool) -> None:
        now = time.time()
        for (ex, side), p in self.ledger.positions(self.mode).items():
            if p["held"] <= 0:
                continue
            bid = self.side_bid(ex, side)
            mids = [(t, (self.mid(b, a) if side == "yes" else 1 - self.mid(b, a)))
                    for t, b, a in self.hist.get(ex, ()) if self.mid(b, a) is not None]
            why = exit_reason(p, bid, mids, now, self.fade_cfg if p.get("strategy") == "fade" else self.cfg)
            if not why or paused:
                continue
            held = p["held"] if not self.live else min(p["held"], abs(self.acct["pos"].get(ex, 0)))
            filled, avg, oid = self.order(ex, side, "sell", held, bid)
            self.ledger.order(order_id=oid, ts=now, mode=self.mode, story_id=p.get("story_id"), exchange_id=ex,
                              race=p["race"], party=p["party"], code=p["code"], side=side, action="sell", qty=held,
                              limit_price=bid, filled=filled, avg_price=avg, target=p["target"], reason=why,
                              strategy=p.get("strategy", "news"))
            self.ledger.event("exit", f"sell {filled}/{held} {side.upper()} {p['race']} / {p['party']} @ {avg}: {why}")

    # ---- news -----------------------------------------------------------------------

    def exposure(self, strategy: str = "news") -> tuple[float, dict[str, float], float, float]:
        """(open cost and cost per race of `strategy`; D-minus-R tilt and today's realized + open
        P&L at bid across both strategies)."""
        open_cost, per_race, tilt, pnl_today = 0.0, {}, 0.0, 0.0
        for (ex, side), p in self.ledger.positions(self.mode).items():
            pnl_today += p["realized_today"]
            if p["held"] <= 0:
                continue
            if p.get("strategy", "news") == strategy:
                open_cost += p["cost"]
                per_race[p["race"]] = per_race.get(p["race"], 0.0) + p["cost"]
            who = lean(p["code"], side)
            tilt += p["cost"] if who == "D" else -p["cost"] if who == "R" else 0.0
            bid = self.side_bid(ex, side)
            pnl_today += p["held"] * (bid - p["avg_cost"]) if bid is not None else 0.0
        return open_cost, per_race, tilt, pnl_today

    def handle_story(self, story: dict, batch: list[dict], paused: bool) -> None:
        cfg, now = self.cfg, time.time()
        age = (now - story["published_ts"]) / 60 if story.get("published_ts") else None
        if age is None or age > cfg.max_story_age_min:
            return self.ledger.story(story, [], None, f"too old ({age and round(age)} min)", None)
        races = news.match_races(f"{story['title']} {story.get('summary', '')}", self.races)[:2]
        if not races:
            return self.ledger.story(story, [], None, "no race matched", None)
        blocks, n = [], 0
        for r in races:
            for l in r.legs:
                q = self.quotes.get(l["exchange_id"])
                mid = self.mid(q.bid, q.ask) if q else None
                if mid is None:
                    continue
                n += 1
                blocks.append({"leg": n, "exchange_id": l["exchange_id"], "race": r.name, "party": l["party"],
                               "code": l["code"], "title": l["title"], "mid": mid, "bid": q.bid, "ask": q.ask,
                               "before": self.mid_at(l["exchange_id"], story["published_ts"])})
        if not blocks:
            return self.ledger.story(story, [r.name for r in races], None, "no prices", None)
        context = [s["title"] for s in batch if s["id"] != story["id"]][: cfg.context_headlines]
        prompt = llm.build_prompt({**story, "published": time.strftime("%H:%M %Z", time.localtime(story["published_ts"]))},
                                  blocks, context)
        t0 = time.time()
        try:
            decision = llm.analyze(cfg, prompt)
        except Exception as exc:                  # model down / bad JSON: no trade
            self.stats["errors"] += 1
            self.last_error = f"model: {exc}"
            return self.ledger.story(story, [r.name for r in races], None, f"model error: {exc}", None)
        latency = time.time() - t0
        self.stats["analyzed"] += 1
        # what the model says each market should move to, and the biggest move (for the dashboard flag)
        by_leg = {b["leg"]: b for b in blocks}
        decision["_legs"] = [{"race": by_leg[a["leg"]]["race"], "party": by_leg[a["leg"]]["party"],
                              "mid": round(by_leg[a["leg"]]["mid"], 4), "new_prob": float(a["new_prob"])}
                             for a in decision.get("affected") or [] if a.get("leg") in by_leg]
        decision["_impact"] = max((abs(l["new_prob"] - l["mid"]) for l in decision["_legs"]), default=0.0)
        decision["_high"] = bool(decision.get("fundamental") and float(decision.get("confidence") or 0) >= cfg.min_confidence
                                 and decision["_impact"] >= cfg.high_impact)
        if decision["_high"]:
            self.ledger.event("high_impact", f"{decision['_impact']:.0%} move: {story['title'][:150]}")
        sigs, why = signals(decision, blocks, cfg)
        outcome = why
        open_cost, per_race, tilt, pnl_today = self.exposure()
        mm = mm_owned(cfg.mm_state)
        for s in sigs:
            self.stats["signals"] += 1
            acct_qty = self.acct["pos"].get(s.exchange_id, 0)
            if paused:
                outcome = "signal, but paused"
            elif pnl_today <= -cfg.daily_loss_stop:
                outcome = f"signal, but daily loss stop ({pnl_today:+.2f})"
            elif s.exchange_id in mm:
                outcome = "signal, but market-maker leg"
            elif s.exchange_id in self.open_legs():
                outcome = "signal, but already holding this market"
            elif (s.side == "yes" and acct_qty < 0) or (s.side == "no" and acct_qty > 0):
                outcome = "signal, but account holds the other side"
            else:
                qty, sized = size(s, self.acct["bankroll"], self.acct["cash"], open_cost,
                                  per_race.get(s.race, 0.0), tilt, cfg)
                if not qty:
                    outcome = f"signal, {sized}"
                    continue
                filled, avg, oid = self.order(s.exchange_id, s.side, "buy", qty, s.limit)
                self.ledger.order(order_id=oid, ts=time.time(), mode=self.mode, story_id=story["id"],
                                  exchange_id=s.exchange_id, race=s.race, party=s.party, code=s.code, side=s.side,
                                  action="buy", qty=qty, limit_price=s.limit, filled=filled, avg_price=avg,
                                  target=s.q, reason=decision.get("reason", "")[:300])
                outcome = f"bought {filled}/{qty} {s.side.upper()} {s.race} / {s.party} @ {avg} ({sized})"
                self.ledger.event("entry", f"{outcome} | {story['title'][:120]}")
                open_cost += filled * (avg or 0)
        self.ledger.story(story, [r.name for r in races], decision, outcome, latency)
        log.info("NEWS %s | %s | %s", story["title"][:80], decision.get("reason", "")[:80], outcome)

    # ---- fades ----------------------------------------------------------------------

    def open_legs(self) -> set[str]:
        return {ex for (ex, _), p in self.ledger.positions(self.mode).items() if p["held"] > 0}

    def scan_spikes(self, paused: bool) -> None:
        """Spikes no news explains -> bet on reversal (see strategy.fade_signal)."""
        cfg, now = self.cfg, time.time()
        found = []
        for ex, h in self.hist.items():
            mids = [(t, self.mid(b, a)) for t, b, a in h if self.mid(b, a) is not None]
            spike = detect_spike(mids, now, cfg)
            q = self.quotes.get(ex)
            if not spike or not q or q.bid is None or q.ask is None or q.ask - q.bid > cfg.fade_max_spread + 1e-9:
                continue
            if now - self.fade_at.get(ex, 0) < cfg.fade_cooldown_min * 60:
                continue
            found.append((abs(spike[2]), ex, spike))
        held = self.open_legs()
        for _, ex, (ref, cur, move) in sorted(found, reverse=True)[: cfg.fade_max_per_cycle]:
            self.fade_at[ex] = now
            self.stats["spikes"] += 1
            race, leg = self.leg_by_ex[ex]
            rec = {"ts": now, "exchange_id": ex, "race": race.name, "party": leg["party"], "ref": ref, "now": cur,
                   "move": move, "volume": None, "headlines": None, "verdict": None}
            decision = self._judge_spike(race, leg, ex, ref, cur, move, rec, held, paused)
            self.ledger.spike(**rec, decision=decision)
            log.info("SPIKE %s / %s %.3f -> %.3f | %s", race.name, leg["party"], ref, cur, decision)

    def _judge_spike(self, race, leg, ex, ref, cur, move, rec, held, paused) -> str:
        cfg, now = self.cfg, time.time()
        if ex in held:
            return "skip: already holding this market"
        start = datetime.utcfromtimestamp(now - (cfg.fade_pre_window_min + 5) * 60).strftime("%Y-%m-%dT%H:%M:%SZ")
        raw = self.client.get(f"/exchanges/{ex}/price-history",
                              {"tournamentId": str(self.tournament["id"]), "resolution": "1m", "from": start})
        candles = [{"t": datetime.fromisoformat(c["time"].replace("Z", "+00:00")).timestamp(),
                    "close": float(c["close"]), "volume": float(c.get("volume") or 0)} for c in raw.get("candles") or []]
        ok, why, vol = confirm_spike(candles, now, cfg)
        rec["volume"] = vol
        if not ok:
            return f"skip: {why}"
        others = [l for l in race.legs if l["exchange_id"] != ex]
        other_txt = None
        if len(others) == 1:                       # two-way race: did the other leg reprice the other way?
            o = others[0]["exchange_id"]
            o_now = self.mid(self.quotes[o].bid, self.quotes[o].ask) if o in self.quotes else None
            o_ref = self.mid_at(o, now - cfg.fade_lookback_min * 60)
            if o_now is not None and o_ref is not None:
                o_move = o_now - o_ref
                other_txt = f"The other party's market moved {o_ref:.3f} -> {o_now:.3f} over the same time."
                if -o_move * (1 if move > 0 else -1) >= cfg.fade_linked_share * abs(move):
                    return f"skip: linked market repriced too ({o_move:+.3f}), looks fundamental"
        recent = self.ledger.rows("SELECT decision FROM stories WHERE races LIKE ? AND seen_ts >= ? AND decision IS NOT NULL",
                                  (f'%"{race.name}"%', now - cfg.fade_news_hours * 3600))
        if any(json.loads(r["decision"]).get("fundamental") for r in recent):
            return "skip: a recent story on this race was judged fundamental"
        try:
            items = news.search(race.query, window=f"{int(cfg.fade_news_hours)}h")
        except Exception as exc:                   # no news check, no fade
            return f"skip: news search failed ({exc})"
        heads = [f"{s['title']} ({time.strftime('%H:%M', time.localtime(s['published_ts']))})"
                 for s in sorted(items, key=lambda s: -(s["published_ts"] or 0))[:8] if s.get("published_ts")]
        rec["headlines"] = len(heads)
        if heads:
            try:
                verdict = llm.analyze(cfg, llm.build_spike_prompt(race.name, leg["party"], ref, cur, cfg.fade_lookback_min,
                                                                  other_txt, heads), llm.SPIKE_SYSTEM)
            except Exception as exc:
                return f"skip: model error ({exc})"
        else:
            verdict = {"justified": False, "confidence": 0.6, "reason": "no headlines on this race"}
        rec["verdict"] = json.dumps(verdict)
        if verdict.get("justified"):
            return f"skip: news justifies it ({verdict.get('reason', '')[:120]})"
        q = self.quotes[ex]
        sig, why = fade_signal({**leg, "race": race.name}, ref, move, q.bid, q.ask, cfg)
        if not sig:
            return f"skip: {why}"
        acct_qty = self.acct["pos"].get(ex, 0)
        if paused:
            return "fade signal, but paused"
        if ex in mm_owned(cfg.mm_state):
            return "fade signal, but market-maker leg"
        if (sig.side == "yes" and acct_qty < 0) or (sig.side == "no" and acct_qty > 0):
            return "fade signal, but account holds the other side"
        open_cost, per_race, tilt, pnl_today = self.exposure("fade")
        if pnl_today <= -cfg.daily_loss_stop:
            return f"fade signal, but daily loss stop ({pnl_today:+.2f})"
        qty, sized = size(sig, self.acct["bankroll"], self.acct["cash"], open_cost, per_race.get(race.name, 0.0),
                          tilt, self.fade_cfg)
        if not qty:
            return f"fade signal, {sized}"
        filled, avg, oid = self.order(ex, sig.side, "buy", qty, sig.limit)
        self.ledger.order(order_id=oid, ts=time.time(), mode=self.mode, story_id=None, exchange_id=ex, race=race.name,
                          party=leg["party"], code=leg["code"], side=sig.side, action="buy", qty=qty,
                          limit_price=sig.limit, filled=filled, avg_price=avg, target=sig.target,
                          reason=f"fade {ref:.3f}->{cur:.3f}: {verdict.get('reason', '')[:200]}", strategy="fade")
        self.stats["fades"] += 1
        out = f"FADE: bought {filled}/{qty} {sig.side.upper()} @ {avg} (target {sig.target}, {sized})"
        self.ledger.event("fade", f"{race.name} / {leg['party']} {ref:.3f}->{cur:.3f}: {out}")
        return out

    def search_tick(self, paused: bool) -> None:
        query = self.queries[self.qi % len(self.queries)]
        self.qi += 1
        try:
            items = news.search(query)
        except Exception as exc:                  # feed hiccup: skip this query
            self.last_error = f"news search: {exc}"
            return
        self.stats["searches"] += 1
        fresh = [s for s in items if s["id"] not in self.seen]
        for s in fresh:
            self.seen.add(s["id"])
            self.stats["stories"] += 1
            self.handle_story(s, items, paused)

    # ---- state + loop ---------------------------------------------------------------

    def write_state(self) -> None:
        pos_rows, unreal, realized = [], 0.0, 0.0
        for (ex, side), p in self.ledger.positions(self.mode).items():
            realized += p["realized"]
            if p["held"] <= 0:
                continue
            bid = self.side_bid(ex, side)
            u = p["held"] * (bid - p["avg_cost"]) if bid is not None else None
            unreal += u or 0.0
            pos_rows.append({**p, "bid": bid, "unrealized": u})
        state = {
            "updated_at": time.time(), "started_at": self.started, "mode": self.mode, "model": self.cfg.model,
            "paused": self.cfg.kill_file.exists(), "stats": self.stats, "last_error": self.last_error,
            "races": len(self.races), "queries": len(self.queries), "cash": self.acct["cash"],
            "pnl": {"realized": round(realized, 4), "unrealized_at_bid": round(unreal, 4)},
            "positions": pos_rows,
            "stories": self.ledger.rows("SELECT * FROM stories WHERE decision IS NOT NULL ORDER BY seen_ts DESC LIMIT 100"),
            "feed": self.ledger.rows("SELECT id, seen_ts, published_ts, title, source, link, races, outcome FROM stories "
                                     "ORDER BY seen_ts DESC LIMIT 80"),
            "orders": self.ledger.rows("SELECT * FROM orders WHERE mode=? ORDER BY ts DESC LIMIT 200", (self.mode,)),
            "events": self.ledger.rows("SELECT * FROM events ORDER BY id DESC LIMIT 50"),
            "spikes": self.ledger.rows("SELECT * FROM spikes ORDER BY id DESC LIMIT 100"),
        }
        tmp = self.cfg.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, default=str))
        tmp.replace(self.cfg.state_path)

    def run(self) -> None:
        signal.signal(signal.SIGTERM, lambda *a: setattr(self, "stop", True))
        signal.signal(signal.SIGINT, lambda *a: setattr(self, "stop", True))
        while not self.stop:
            try:
                self.setup()
                break
            except Exception as exc:
                log.warning("setup failed, retrying in 60 s: %s", exc)
                time.sleep(60)
        while not self.stop:
            started = time.time()
            paused = self.cfg.kill_file.exists()       # paused: analyze and log, never trade
            try:
                if started - self.quotes_at >= self.cfg.quotes_every_s:
                    self.refresh_quotes()
                    self.manage_exits(paused)
                    if self.cfg.fade_enabled:
                        self.scan_spikes(paused)
                    self.write_state()
                self.search_tick(paused)
            except ApiError as exc:
                self.last_error = str(exc)
                log.warning("tick failed: %s", exc)
            except Exception as exc:
                self.last_error = repr(exc)
                log.exception("tick crashed")
            while not self.stop and time.time() - started < self.cfg.query_every_s:
                time.sleep(0.2)
        self.ledger.event("stop", "graceful stop")
