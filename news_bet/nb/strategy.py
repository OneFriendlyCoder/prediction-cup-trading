"""Rules between the model and the exchange (pure functions, prices in the bought side's own terms).

Entry (per affected leg the model names):
  gap = model probability - our mid;  trade only if |gap| >= min_gap, confidence high, story fundamental
  and novel, and the price has NOT already moved max_anticipated of the way since the story was published
  (the part the market already priced; Tsang & Yang 2026: prices react to the unanticipated part).
  Two legs of one race moving the same way is contradictory news reading -> no trade.
  limit = side probability - entry_margin; buy only if the side's ask <= limit.
Size:  1/8 Kelly on (q - price), capped per trade, per race, by the pool, by party tilt and by cash.
Exit (first that applies): target reached, stop-loss, price stable for a window, max hold time.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

TICK = 0.005


def floor_tick(p: float) -> float:
    return round(math.floor(p / TICK + 1e-9) * TICK, 3)


@dataclass
class Signal:
    exchange_id: str
    race: str
    party: str
    code: str
    side: str            # "yes" | "no"
    q: float             # model probability of the side
    price: float         # best price to buy the side now
    limit: float
    gap: float           # model probability - mid (YES terms)
    target: float | None = None   # exit target for the side (news: q; fade: partial retrace)


def signals(decision: dict, blocks: list[dict], cfg) -> tuple[list[Signal], str]:
    """blocks: [{leg, exchange_id, race, party, code, mid, before, bid, ask}] as shown to the model."""
    if not decision.get("fundamental"):
        return [], "not fundamental"
    if not decision.get("novel", True) or decision.get("already_priced"):
        return [], "not new / already priced"
    conf = float(decision.get("confidence") or 0)
    if conf < cfg.min_confidence:
        return [], f"confidence {conf:.2f} < {cfg.min_confidence}"
    by_leg = {b["leg"]: b for b in blocks}
    affected = [a for a in decision.get("affected") or [] if a.get("leg") in by_leg][: cfg.max_markets_per_story]
    moves: dict[str, list[float]] = {}
    for a in affected:
        b = by_leg[a["leg"]]
        moves.setdefault(b["race"], []).append(float(a["new_prob"]) - b["mid"])
    for race, gaps in moves.items():          # two-way race: legs must move in opposite directions
        if len(gaps) == 2 and len([b for b in blocks if b["race"] == race]) == 2 and gaps[0] * gaps[1] > 0:
            return [], f"contradictory moves in {race}"
    out, why = [], []
    for a in affected:
        b = by_leg[a["leg"]]
        p = min(0.99, max(0.01, float(a["new_prob"])))
        gap = p - b["mid"]
        if abs(gap) < cfg.min_gap:
            why.append(f"{b['party']}: gap {gap:+.3f} too small")
            continue
        if b.get("before") is None:
            why.append(f"{b['party']}: no price at publish time")
            continue
        total = p - b["before"]
        if total and (b["mid"] - b["before"]) / total >= cfg.max_anticipated - 1e-9:
            why.append(f"{b['party']}: already moved {(b['mid'] - b['before']) / total:.0%} of the way")
            continue
        side = "yes" if gap > 0 else "no"
        q = p if side == "yes" else 1 - p
        price = b["ask"] if side == "yes" else (1 - b["bid"] if b["bid"] is not None else None)
        limit = floor_tick(q - cfg.entry_margin)
        if price is None or price > limit + 1e-9:
            why.append(f"{b['party']}: {side} costs {price} > limit {limit}")
            continue
        out.append(Signal(b["exchange_id"], b["race"], b["party"], b["code"], side, round(q, 4), price, limit, round(gap, 4)))
    return out, "; ".join(why) or "ok"


def lean(code: str, side: str) -> str | None:
    if code not in ("D", "R"):
        return None
    return code if side == "yes" else ("R" if code == "D" else "D")


def size(sig: Signal, bankroll: float, cash: float, open_cost: float, race_cost: float, tilt: float, cfg) -> tuple[int, str]:
    """tilt = open cost leaning D - open cost leaning R."""
    f = cfg.kelly_fraction * max(0.0, (sig.q - sig.limit) / (1 - sig.limit))
    who = lean(sig.code, sig.side)
    rooms = {
        "kelly": f * bankroll,
        "per trade": cfg.max_per_trade,
        "per race": cfg.max_per_race - race_cost,
        "pool": cfg.max_open - open_cost,
        "party tilt": (cfg.max_party_tilt - tilt) if who == "D" else (cfg.max_party_tilt + tilt) if who == "R" else math.inf,
        "cash": cash - cfg.min_cash,
    }
    binding = min(rooms, key=lambda k: rooms[k])
    qty = int(max(0.0, rooms[binding]) // sig.limit) if sig.limit > 0 else 0
    return (qty, f"sized by {binding}") if qty >= 1 else (0, f"no room: {binding}")


def exit_reason(pos: dict, bid: float | None, mids: list[tuple[float, float]], now: float, cfg) -> str | None:
    """pos: {avg_cost, target, opened_ts}; bid: best bid for our side; mids: [(ts, mid of our side)]."""
    if bid is None:
        return None
    if bid >= pos["target"] - cfg.target_band - 1e-9:
        return f"target: bid {bid:.3f} reached {pos['target']:.3f}"
    if bid <= pos["avg_cost"] - cfg.stop_loss + 1e-9:
        return f"stop: bid {bid:.3f} vs entry {pos['avg_cost']:.3f}"
    window = [m for t, m in mids if t >= now - cfg.stable_window_min * 60]
    if now - pos["opened_ts"] >= cfg.stable_window_min * 60 and len(window) >= 3 and max(window) - min(window) <= cfg.stable_range:
        return f"stable: mid within {max(window) - min(window):.3f} for {cfg.stable_window_min:.0f} min"
    if now - pos["opened_ts"] >= cfg.max_hold_h * 3600:
        return f"time: held {cfg.max_hold_h:.0f} h"
    return None


# ---- fades: reversal of spikes that no news explains ----------------------------------

def detect_spike(mids: list[tuple[float, float]], now: float, cfg) -> tuple[float, float, float] | None:
    """mids: [(ts, YES mid)] oldest first. (ref, now, move) if the mid moved >= fade_min_move since
    fade_lookback_min ago."""
    past = [m for t, m in mids if t <= now - cfg.fade_lookback_min * 60]
    if not past or not mids:
        return None
    ref, cur = past[-1], mids[-1][1]
    return (ref, cur, cur - ref) if abs(cur - ref) >= cfg.fade_min_move - 1e-9 else None


def confirm_spike(candles: list[dict], now: float, cfg) -> tuple[bool, str, float]:
    """1-minute candles [{t (unix), close, volume}]: stable before the spike, and real trading during it."""
    start_spike = now - cfg.fade_lookback_min * 60
    pre = [c["close"] for c in candles if now - cfg.fade_pre_window_min * 60 <= c["t"] < start_spike]
    vol = sum(c["volume"] for c in candles if c["t"] >= start_spike - 60)
    if len(pre) < 3:
        return False, "too few trades before the spike to call it a spike", vol
    if max(pre) - min(pre) > cfg.fade_max_pre_range + 1e-9:
        return False, f"not stable before (range {max(pre) - min(pre):.3f})", vol
    if vol < cfg.fade_min_volume:
        return False, f"only {vol:.0f} shares traded in the move", vol
    return True, "ok", vol


def fade_signal(leg: dict, ref: float, move: float, bid: float | None, ask: float | None, cfg) -> tuple[Signal | None, str]:
    """Bet the price goes back toward ref: it rose -> buy NO, it fell -> buy YES."""
    side = "no" if move > 0 else "yes"
    q = (1 - ref) if side == "no" else ref                       # fair value for the side = pre-spike level
    price = (1 - bid if bid is not None else None) if side == "no" else ask
    limit = floor_tick(q - cfg.fade_entry_margin)
    if price is None or price > limit + 1e-9:
        return None, f"{side} costs {price} > limit {limit}"
    target = round(q - (1 - cfg.fade_retrace) * abs(move), 4)
    return Signal(leg["exchange_id"], leg["race"], leg["party"], leg["code"], side, round(q, 4), price, limit,
                  round(-move, 4), target), "ok"
