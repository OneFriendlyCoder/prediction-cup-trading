"""Our tournament's markets, one row per exchange (same race grouping as the arb engine)."""
from __future__ import annotations

from arb.groups import TITLE_RE, iter_pages, load_details_cache


def market_rows(client, tournament_id: str, details_cache) -> list[dict]:
    """One row per exchange: market id, title, party, race, group (same grouping as the arb engine)."""
    details = load_details_cache(details_cache)
    rows = []
    for market in iter_pages(client, "/markets", {"status": "open", "limit": 100, "tournamentId": tournament_id}):
        mid = str(market["id"])
        info = (details.get(mid) or {}).get("details") or {}
        match = TITLE_RE.match(str(market.get("title") or ""))
        race = info.get("raceName") or (match.group("race") if match else market.get("title"))
        party = info.get("winnerName") or (match.group("party") if match else "?")
        group = (f"race:{info['raceId']}:{info.get('stageId') or '-'}" if info.get("raceId")
                 else f"title:{str(race).lower()}")
        for exchange in market.get("exchanges") or []:
            rows.append({"exchange_id": str(exchange["id"]), "market_id": mid, "title": market.get("title"),
                         "party": party, "race": race, "group_id": group})
    return rows
