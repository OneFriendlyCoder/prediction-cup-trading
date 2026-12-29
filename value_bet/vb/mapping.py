"""Match our markets to Kalshi markets, and turn Kalshi prices into a fair probability.

Our markets are "Will <party> win <race>?". Kalshi has, per race, one event with a market per
candidate whose ticker ends in a party code (D / DEM, R / GOP / REP, or a candidate code for
independents). Kalshi lists some governorships only as Governor-Senate combos (NH, KS, NE):
there P(governor party X) = sum of the combos whose first half is X.

Fair value of a leg (de-vigged Kalshi mid):
    mid_i   = (bid_i + ask_i) / 2 for every candidate market in the event
    fair    = mid_leg / sum(mid_i)            (combo: sum of matching mids / sum of all mids)
Usable only if the leg's Kalshi spread, the event's overround and the traded volume pass the
limits in config.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass

from .kalshi import quote

STATES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California",
    "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware", "FL": "Florida", "GA": "Georgia",
    "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois", "IN": "Indiana", "IA": "Iowa", "KS": "Kansas",
    "KY": "Kentucky", "LA": "Louisiana", "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts",
    "MI": "Michigan", "MN": "Minnesota", "MS": "Mississippi", "MO": "Missouri", "MT": "Montana",
    "NE": "Nebraska", "NV": "Nevada", "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico",
    "NY": "New York", "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma",
    "OR": "Oregon", "PA": "Pennsylvania", "RI": "Rhode Island", "SC": "South Carolina",
    "SD": "South Dakota", "TN": "Tennessee", "TX": "Texas", "UT": "Utah", "VT": "Vermont",
    "VA": "Virginia", "WA": "Washington", "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming",
}
STATE_NAMES = set(STATES.values())

CONTROL_RE = re.compile(r"^Which party will win the U\.S\. (Senate|House)\?$")
SENATE_RE = re.compile(r"^(.+?) Senate winner\?$")
GOV_RE = re.compile(r"^(.+?) [Gg]overnor [Ww]inner\??(?: \(Party\))?$")
HOUSE_RE = re.compile(r"^([A-Z]{2})-(\d+|AL) House winner\?\s*$")
COMBO_RE = re.compile(r"^(.+?) Governor-Senate combo$")


def race_of_event(event: dict) -> tuple[str, str] | None:
    """(our race name, "party" | "combo") for a 2026 Kalshi race event, else None."""
    title = str(event.get("title") or "").strip()
    ticker = str(event.get("event_ticker") or "")
    if "(2028)" in title or "(Person)" in title:
        return None
    # Kalshi's ticker years are inconsistent; its subtitle says which election: the Nov 2026 New
    # Hampshire race is GOVPARTYNH-28 ("In 2026"). Some governor races are labelled by the year the
    # winner takes office: Kansas is GOVPARTYKS-27 ("In 2027"). The only other 2027 governor
    # race (Mississippi; also KY, LA) is not in our tournament, so a -27 governor event is ours.
    in_2026 = "-26" in ticker or "2026" in ticker or "2026" in str(event.get("sub_title") or "")
    inaugural_gov = "-27" in ticker and bool(GOV_RE.match(title))
    if not (in_2026 or inaugural_gov):
        return None
    if m := CONTROL_RE.match(title):
        return f"U.S. {m.group(1)}", "party"
    if (m := SENATE_RE.match(title)) and m.group(1) in STATE_NAMES:
        return f"U.S. Senate {m.group(1)}", "party"
    if (m := GOV_RE.match(title)) and m.group(1) in STATE_NAMES:
        return f"Governor of {m.group(1)}", "party"
    if (m := HOUSE_RE.match(title)) and m.group(1) in STATES and m.group(2) != "AL":
        return f"U.S. House {STATES[m.group(1)]} District {int(m.group(2))}", "party"
    if (m := COMBO_RE.match(title)) and m.group(1) in STATE_NAMES:
        return f"Governor of {m.group(1)}", "combo"
    return None


def kalshi_party(event_ticker: str, market: dict) -> str:
    code = market["ticker"][len(event_ticker) + 1:] if market["ticker"].startswith(event_ticker) \
        else market["ticker"].rsplit("-", 1)[-1]
    sub = str(market.get("yes_sub_title") or "").lower()
    if code in ("D", "DEM") or sub.startswith("democratic"):
        return "D"
    if code in ("R", "GOP", "REP") or sub.startswith("republican"):
        return "R"
    return f"I:{code}"


def our_party(party: str) -> str:
    p = str(party).lower()
    if p.startswith("democratic"):
        return "D"
    if p.startswith("republican"):
        return "R"
    return "I"


def combo_party(code: str) -> str:
    return {"DEM": "D", "REP": "R", "IND": "I"}.get(code[:3], "?")


def build_mapping(events: list[dict]) -> dict[str, dict]:
    """race -> {"kind", "event", "volume", "markets": {ticker: code}}; best event per race."""
    best: dict[str, dict] = {}
    for event in events:
        found = race_of_event(event)
        if not found:
            continue
        race, kind = found
        et = event["event_ticker"]
        markets = event.get("markets") or []
        if kind == "combo":
            codes = {m["ticker"]: m["ticker"].rsplit("-", 1)[-1] for m in markets}
            parties = {combo_party(c) for c in codes.values()}
        else:
            codes = {m["ticker"]: kalshi_party(et, m) for m in markets}
            parties = set(codes.values())
        volume = sum(quote(m)[2] for m in markets)
        # Prefer events that list both major parties, then a real party event over a combo, then volume.
        score = (("D" in parties) + ("R" in parties), kind == "party", volume)
        current = best.get(race)
        if current is None or score > current["_score"]:
            best[race] = {"kind": kind, "event": et, "title": event.get("title"), "series": event.get("series_ticker"),
                          "volume": round(volume, 2), "markets": codes, "_score": score}
    for entry in best.values():
        entry.pop("_score", None)
    return best


def kalshi_urls(entry: dict) -> tuple[str, str]:
    """(event page, series page) on kalshi.com for a mapped race."""
    event = str(entry["event"])
    series = str(entry.get("series") or event.split("-")[0]).lower()
    slug = re.sub(r"[^a-z0-9]+", "-", str(entry.get("title") or series).lower()).strip("-") or series
    return f"https://kalshi.com/markets/{series}/{slug}/{event.lower()}", f"https://kalshi.com/markets/{series}"


def leg_tickers(entry: dict, party: str) -> list[str]:
    """Kalshi tickers that make up our leg's outcome (party "D" / "R" / "I")."""
    if entry["kind"] == "combo":
        return [t for t, c in entry["markets"].items() if combo_party(c) == party]
    if party in ("D", "R"):
        return [t for t, c in entry["markets"].items() if c == party]
    independents = [t for t, c in entry["markets"].items() if c.startswith("I:")]
    return independents if len(independents) == 1 else []


@dataclass
class Fair:
    prob: float | None
    spread: float | None
    volume: float
    overround: float | None
    ok: bool
    reason: str
    tickers: tuple[str, ...] = ()


def _mid(bid, ask) -> tuple[float, float] | None:
    if bid is not None and ask is not None:
        return (bid + ask) / 2, ask - bid
    if ask is not None:                       # nobody bids: true value between 0 and ask
        return ask / 2, ask
    if bid is not None:
        return (bid + 1) / 2, 1 - bid
    return None


def compute_fair(entry: dict, party: str, prices: dict[str, dict], cfg) -> Fair:
    legs = leg_tickers(entry, party)
    if not legs:
        return Fair(None, None, 0.0, None, False, "no Kalshi market for this party")
    mids, spreads, volumes = {}, {}, {}
    for ticker in entry["markets"]:
        market = prices.get(ticker)
        if not market:
            continue
        bid, ask, volume = quote(market)
        found = _mid(bid, ask)
        if found:
            mids[ticker], spreads[ticker] = found
            volumes[ticker] = volume
    total = sum(mids.values())
    quoted = [t for t in legs if t in mids]
    if not quoted or total <= 0:
        return Fair(None, None, 0.0, None, False, "Kalshi leg not quoted", tuple(legs))
    prob = sum(mids[t] for t in quoted) / total
    spread = math.sqrt(sum(spreads[t] ** 2 for t in quoted))
    volume = sum(volumes[t] for t in quoted)
    overround = total - 1.0
    reason = "ok"
    if len(quoted) < len(legs):
        reason = "part of the Kalshi leg is unquoted"
    elif abs(overround) > cfg.max_overround:
        reason = f"Kalshi prices add to {total:.2f}"
    elif spread > cfg.max_kalshi_spread:
        reason = f"Kalshi spread {spread:.3f} too wide"
    elif volume < cfg.min_kalshi_volume:
        reason = f"Kalshi volume {volume:,.0f} too low"
    return Fair(round(prob, 5), round(spread, 5), round(volume, 2), round(overround, 4),
                reason == "ok", reason, tuple(legs))
