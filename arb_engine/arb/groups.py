"""Build arb groups: separate binary markets on the same race, one per party.

Every election market here is binary ("Will the Democratic Party win the Alaska Senate?").
Each market's node tree carries structured `contract_details`:
    raceId, stageId, raceName, winnerName, resolutionType == "Party Winner"
Markets sharing (raceId, stageId) with different winnerName are one race. At most one party
can win, so the group's YES legs are mutually exclusive.

Markets without a raceId (the Freeform chamber-control markets, e.g. "Will the Democratic
Party win the U.S. Senate?") are grouped by the race name parsed from the title.

Arb kinds per group:
  all_no  - always allowed: mutual exclusivity is enough (if nobody listed wins, NO pays more).
  all_yes - only for groups in Config.exhaustive_groups, after you have confirmed that one of
            the listed parties MUST win. It is NOT safe by default: an independent can win a
            seat, and a 50-50 Senate means neither party holds a "majority of seats".
"""
from __future__ import annotations

import json
import logging
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from .client import ApiError
from .config import Config
from .models import ArbGroup, Leg

log = logging.getLogger(__name__)

TITLE_RE = re.compile(r"^Will the (?P<party>.+?) (?:Party )?win (?:the )?(?P<race>.+?)\?$")


def iter_pages(client, path: str, params: dict[str, Any]) -> Iterator[dict]:
    cursor = None
    while True:
        query = dict(params)
        if cursor:
            query["cursor"] = cursor
        payload = client.get(path, query)
        yield from payload.get("data") or []
        pagination = payload.get("pagination") or {}
        cursor = pagination.get("nextCursor")
        if not pagination.get("hasMore") or not cursor:
            return


def parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


# --- contract details (cached: they do not change) ------------------------------------------

def load_details_cache(path: Path) -> dict[str, dict]:
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_details_cache(path: Path, cache: dict[str, dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cache, indent=1, sort_keys=True))


def fetch_contract_details(client, market_id: str, tournament_id: str | None) -> dict:
    payload = client.get(f"/markets/{market_id}/nodes", {"tournamentId": tournament_id})
    root = payload.get("root") or {}
    details = root.get("contract_details") or root.get("contractDetails") or {}
    return {
        "node_type": root.get("node_type") or root.get("nodeType"),
        "contract_type": root.get("contract_type") or root.get("contractType"),
        "details": details,
    }


# --- grouping ---------------------------------------------------------------------------------

def group_key(market: dict, contract: dict) -> tuple[str, str, str] | None:
    """(group_id, label, party) for a market, or None if it is not a party-winner market."""
    details = contract.get("details") or {}
    if (
        contract.get("node_type") == "contract"
        and details.get("resolutionType") == "Party Winner"
        and details.get("raceId")
        and details.get("winnerName")
    ):
        group_id = f"race:{details['raceId']}:{details.get('stageId') or '-'}"
        label = str(details.get("raceName") or market.get("title") or group_id)
        return group_id, label, str(details["winnerName"])
    match = TITLE_RE.match(str(market.get("title") or "").strip())
    if match:
        race = match.group("race").strip()
        return f"title:{race.lower()}", race, match.group("party").strip()
    return None


def build_groups(
    markets: list[dict], contracts: dict[str, dict], cfg: Config, now: datetime
) -> tuple[list[ArbGroup], list[tuple[str, str]]]:
    """Returns (valid groups, skipped [(group_or_market, reason)])."""
    skipped: list[tuple[str, str]] = []
    buckets: dict[str, list[tuple[dict, str, str]]] = defaultdict(list)

    for market in markets:
        market_id = str(market.get("id"))
        if market_id in cfg.exclude_markets:
            skipped.append((market_id, "market excluded by config"))
            continue
        if market.get("status") != "open" or market.get("isComposite"):
            skipped.append((market_id, "not an open simple market"))
            continue
        if len(market.get("exchanges") or []) != 1:
            skipped.append((market_id, "not binary (one exchange)"))
            continue
        key = group_key(market, contracts.get(market_id) or {})
        if key is None:
            skipped.append((market_id, "not a party-winner market"))
            continue
        group_id, label, party = key
        buckets[group_id].append((market, label, party))

    groups: list[ArbGroup] = []
    for group_id, members in sorted(buckets.items()):
        label = members[0][1]
        parties = [party for _, _, party in members]
        settlements = {market.get("settlementDate") for market, _, _ in members}
        if group_id in cfg.exclude_groups:
            skipped.append((group_id, "group excluded by config"))
            continue
        if len(members) < 2:
            skipped.append((group_id, f"only one market ({label})"))
            continue
        if len(members) > cfg.max_legs:
            skipped.append((group_id, f"{len(members)} legs exceeds multi-leg limit"))
            continue
        if len(set(parties)) != len(parties):
            skipped.append((group_id, f"duplicate party markets {parties}"))
            continue
        if len(settlements) != 1:
            skipped.append((group_id, "legs settle at different times"))
            continue
        settlement = parse_dt(next(iter(settlements)))
        if settlement and settlement - now < timedelta(minutes=cfg.min_minutes_to_settlement):
            skipped.append((group_id, "settles too soon"))
            continue

        exhaustive = group_id in cfg.exhaustive_groups
        legs = tuple(
            Leg(
                market_id=str(market["id"]),
                exchange_id=str(market["exchanges"][0]["id"]),
                party=party,
                title=str(market.get("title") or ""),
            )
            for market, _, party in sorted(members, key=lambda m: m[2])
        )
        groups.append(
            ArbGroup(
                group_id=group_id,
                label=label,
                legs=legs,
                allow_all_yes=exhaustive,
                allow_all_no=True,
                settlement_date=settlement,
                notes="exhaustive: config" if exhaustive else "all_no only",
            )
        )
    return groups, skipped


def discover_groups(
    client,
    cfg: Config,
    tournament_id: str | None,
    now: datetime | None = None,
) -> tuple[list[ArbGroup], list[tuple[str, str]]]:
    now = now or datetime.now(timezone.utc)
    markets = list(
        iter_pages(client, "/markets", {"status": "open", "limit": 100, "tournamentId": tournament_id})
    )
    cache = load_details_cache(cfg.details_cache)
    missing = [str(m.get("id")) for m in markets if str(m.get("id")) not in cache]
    if missing:
        log.info("fetching contract details for %d markets (cached afterwards)", len(missing))
    for count, market_id in enumerate(missing, 1):
        try:
            cache[market_id] = fetch_contract_details(client, market_id, tournament_id)
        except ApiError as exc:
            log.warning("contract details for market %s failed: %s", market_id, exc)
        if count % 25 == 0:
            save_details_cache(cfg.details_cache, cache)
            log.info("  %d/%d", count, len(missing))
    if missing:
        save_details_cache(cfg.details_cache, cache)
    return build_groups(markets, cache, cfg, now)
