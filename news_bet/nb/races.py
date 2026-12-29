"""Our tournament's races: legs (one binary market per party), a news query, and story matching."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from arb.groups import TITLE_RE, iter_pages, load_details_cache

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
ABBR = {v: k for k, v in STATES.items()}
# AP-style abbreviations used in headlines ("Pa. governor's race"); the 8 short names have none.
AP = {"Alabama": "Ala.", "Arizona": "Ariz.", "Arkansas": "Ark.", "California": "Calif.", "Colorado": "Colo.",
      "Connecticut": "Conn.", "Delaware": "Del.", "Florida": "Fla.", "Georgia": "Ga.", "Illinois": "Ill.",
      "Indiana": "Ind.", "Kansas": "Kan.", "Kentucky": "Ky.", "Louisiana": "La.", "Maryland": "Md.",
      "Massachusetts": "Mass.", "Michigan": "Mich.", "Minnesota": "Minn.", "Mississippi": "Miss.",
      "Missouri": "Mo.", "Montana": "Mont.", "Nebraska": "Neb.", "Nevada": "Nev.", "New Hampshire": "N.H.",
      "New Jersey": "N.J.", "New Mexico": "N.M.", "New York": "N.Y.", "North Carolina": "N.C.",
      "North Dakota": "N.D.", "Oklahoma": "Okla.", "Oregon": "Ore.", "Pennsylvania": "Pa.",
      "Rhode Island": "R.I.", "South Carolina": "S.C.", "South Dakota": "S.D.", "Tennessee": "Tenn.",
      "Vermont": "Vt.", "Virginia": "Va.", "Washington": "Wash.", "West Virginia": "W.Va.",
      "Wisconsin": "Wis.", "Wyoming": "Wyo."}


def _state(name: str) -> re.Pattern:
    """The state's name, or its AP abbreviation (the trailing dot is part of it, so no \b after)."""
    ap = AP.get(name)
    return re.compile(rf"\b{re.escape(name)}\b" + (rf"|\b{re.escape(ap)}" if ap else ""), re.I)


def party_code(party: str) -> str:
    p = str(party).lower()
    return "D" if p.startswith("democratic") else "R" if p.startswith("republican") else "I"


@dataclass
class Race:
    name: str                                   # e.g. "U.S. House Texas District 15"
    legs: list[dict] = field(default_factory=list)   # {exchange_id, party, code, title}
    query: str = ""
    patterns: list[list[re.Pattern]] = field(default_factory=list)   # any group whose patterns ALL match

    def matches(self, text: str) -> bool:
        return any(all(p.search(text) for p in group) for group in self.patterns)


def _w(s: str) -> re.Pattern:
    return re.compile(rf"\b{s}\b", re.I)


def describe(name: str) -> tuple[str, list[list[re.Pattern]]]:
    """News query and match patterns for one race name."""
    if name == "U.S. Senate":
        return "Senate majority midterms 2026", [[_w(r"senate (majority|control)")], [_w("control of the senate")]]
    if name == "U.S. House":
        return "House majority midterms 2026", [[_w(r"house (majority|control)")], [_w("control of the house")]]
    m = re.match(r"U\.S\. House (.+) District (\d+)$", name)
    if m:
        state, n = m.group(1), int(m.group(2))
        ab = ABBR.get(state, "")
        dist = _w(rf"({n}(st|nd|rd|th) (congressional )?district|district {n}|district no\. {n})")
        return (f"{state} {n}{'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')} "
                f"congressional district race"), [[_w(rf"{ab}-0?{n}")], [_state(state), dist]]
    m = re.match(r"U\.S\. Senate (.+)$", name)
    if m:
        return f"{m.group(1)} Senate race", [[_state(m.group(1)), _w(r"(u\.s\. )?senat(e|or)")]]
    m = re.match(r"Governor of (.+)$", name)
    if m:
        return f"{m.group(1)} governor race", [[_state(m.group(1)), _w(r"(governor|gubernatorial)")]]
    return name, [[_w(re.escape(name))]]


def load_races(client, tournament_id: str, details_cache) -> list[Race]:
    details = load_details_cache(details_cache)
    races: dict[str, Race] = {}
    for market in iter_pages(client, "/markets", {"limit": 100, "tournamentId": tournament_id, "status": "open"}):
        info = (details.get(str(market["id"])) or {}).get("details") or {}
        match = TITLE_RE.match(str(market.get("title") or ""))
        name = info.get("raceName") or (match.group("race") if match else market.get("title"))
        party = info.get("winnerName") or (match.group("party") if match else "?")
        race = races.get(name)
        if race is None:
            query, patterns = describe(name)
            race = races[name] = Race(name, query=query, patterns=patterns)
        for ex in market.get("exchanges") or []:
            race.legs.append({"exchange_id": str(ex["id"]), "party": party, "code": party_code(party),
                              "title": market.get("title")})
    return sorted(races.values(), key=lambda r: r.name)
