from datetime import datetime, timedelta, timezone

import pytest

from arb.books import fetch_quotes, parse_exchange_book
from arb.client import ApiClient, ApiError
from arb.config import load_config, load_env_file
from arb.groups import build_groups, group_key
from tests.helpers import FakeClient, make_config

NOW = datetime(2026, 10, 1, tzinfo=timezone.utc)


# --- books ---------------------------------------------------------------------------------

def test_parse_exchange_book_sorts_and_filters():
    payload = {
        "exchangeId": 7, "asOf": {"sequence": 42, "at": "x"},
        "bids": [{"price": 0.30, "quantity": 5}, {"price": 0.32, "quantity": 0},
                 {"price": 0.31, "quantity": 2}],
        "asks": [{"price": 0.40, "quantity": 1}, {"price": 0.35, "quantity": 3}],
    }
    eb = parse_exchange_book(payload, "7")
    assert [l.price for l in eb.bids] == [0.31, 0.30]      # zero-qty level dropped
    assert [l.price for l in eb.asks] == [0.35, 0.40]
    assert eb.as_of_sequence == 42


def test_fetch_quotes_chunks_by_100():
    def prices(params):
        ids = params["ids"].split(",")
        return {"data": [{"exchangeId": i, "bestBid": 0.4, "bestAsk": None} for i in ids]}
    client = FakeClient({("GET", "/exchanges/prices"): prices})
    quotes = fetch_quotes(client, [str(i) for i in range(250)], "t1")
    assert len(client.calls) == 3 and len(quotes) == 250
    assert quotes["7"].bid == 0.4 and quotes["7"].ask is None


# --- groups --------------------------------------------------------------------------------

def market(mid, party, race="Rhode Island Senate", exchange=None, **overrides):
    base = {"id": mid, "title": f"Will the {party} Party win the {race}?", "status": "open",
            "isComposite": False, "settlementDate": "2026-11-04T17:00:00Z",
            "exchanges": [{"id": exchange or f"x{mid}", "option": "YES"}]}
    base.update(overrides)
    return base


def contract(race_id, winner, stage="1", race_name="U.S. Senate Rhode Island"):
    return {"node_type": "contract", "contract_type": "Election Outcome",
            "details": {"raceId": race_id, "stageId": stage, "raceName": race_name,
                        "winnerName": winner, "resolutionType": "Party Winner"}}


def test_group_key_prefers_structured_details():
    key = group_key(market("1", "Democratic"), contract("62978", "Democratic Party"))
    assert key == ("race:62978:1", "U.S. Senate Rhode Island", "Democratic Party")


def test_group_key_falls_back_to_title():
    key = group_key(market("153", "Democratic", race="U.S. Senate"), {"node_type": "contract",
                    "contract_type": "Freeform", "details": {"description": "..."}})
    assert key == ("title:u.s. senate", "U.S. Senate", "Democratic")
    assert group_key({"title": "Something else"}, {}) is None


def test_build_groups_pairs_parties_by_race():
    markets = [market("1", "Democratic"), market("2", "Republican"),
               market("3", "Democratic", race="Delaware Senate"),
               market("4", "Independent", race="Rhode Island Governor"),
               market("5", "Democratic", race="Rhode Island Governor"),
               market("6", "Republican", race="Rhode Island Governor")]
    contracts = {"1": contract("10", "Democratic Party"), "2": contract("10", "Republican Party"),
                 "3": contract("11", "Democratic Party", race_name="U.S. Senate Delaware"),
                 "4": contract("12", "Independent", race_name="Governor of Rhode Island"),
                 "5": contract("12", "Democratic Party", race_name="Governor of Rhode Island"),
                 "6": contract("12", "Republican Party", race_name="Governor of Rhode Island")}
    groups, skipped = build_groups(markets, contracts, make_config(), NOW)
    by_id = {g.group_id: g for g in groups}
    assert set(by_id) == {"race:10:1", "race:12:1"}
    assert by_id["race:12:1"].exchange_ids == ("x5", "x4", "x6")   # sorted by party name
    assert all(g.allowed_kinds() == ["all_no"] for g in groups)
    assert ("race:11:1", "only one market (U.S. Senate Delaware)") in skipped


def test_exhaustive_groups_enable_all_yes():
    markets = [market("1", "Democratic"), market("2", "Republican")]
    contracts = {"1": contract("10", "Democratic Party"), "2": contract("10", "Republican Party")}
    cfg = make_config(exhaustive_groups=frozenset({"race:10:1"}))
    [group], _ = build_groups(markets, contracts, cfg, NOW)
    assert group.allowed_kinds() == ["all_yes", "all_no"]


@pytest.mark.parametrize("second,cfg_overrides,expected", [
    (market("2", "Democratic"), {}, "duplicate party"),
    (market("2", "Republican", settlementDate="2026-12-01T00:00:00Z"), {}, "different times"),
    (market("2", "Republican"), {"exclude_groups": frozenset({"race:10:1"})}, "group excluded"),
])
def test_group_skips(second, cfg_overrides, expected):
    winner = "Democratic Party" if "Democratic" in second["title"] else "Republican Party"
    contracts = {"1": contract("10", "Democratic Party"), "2": contract("10", winner)}
    groups, skipped = build_groups([market("1", "Democratic"), second], contracts,
                                   make_config(**cfg_overrides), NOW)
    assert groups == [] and any(expected in reason for _, reason in skipped)


def test_settles_too_soon_and_non_binary_skipped():
    soon = (NOW + timedelta(minutes=5)).isoformat()
    markets = [market("1", "Democratic", settlementDate=soon), market("2", "Republican", settlementDate=soon),
               market("3", "Green", exchanges=[{"id": "a"}, {"id": "b"}])]
    contracts = {"1": contract("10", "Democratic Party"), "2": contract("10", "Republican Party")}
    groups, skipped = build_groups(markets, contracts, make_config(), NOW)
    reasons = [reason for _, reason in skipped]
    assert groups == [] and "settles too soon" in reasons and "not binary (one exchange)" in reasons


# --- config --------------------------------------------------------------------------------

def test_env_file_parsing(tmp_path):
    env = tmp_path / ".env"
    env.write_text('# comment\nexport SUPERMARKET_API_KEY="abc"\nARB_MAX_SETS=25\nBAD LINE\n')
    assert load_env_file(env) == {"SUPERMARKET_API_KEY": "abc", "ARB_MAX_SETS": "25"}


def test_env_file_inline_comments(tmp_path):
    env = tmp_path / ".env"
    env.write_text('ARB_MIN_EDGE=0.01   # two ticks\nA="x # kept"\nB=y#notacomment\n')
    assert load_env_file(env) == {"ARB_MIN_EDGE": "0.01", "A": "x # kept", "B": "y#notacomment"}


def test_load_config_reads_only_key_and_url(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("SUPERMARKET_API_KEY=abc\nSUPERMARKET_BASE_URL=https://h/api/v1/\nARB_MAX_SETS=99\n")
    monkeypatch.delenv("SUPERMARKET_API_KEY", raising=False)
    monkeypatch.delenv("SUPERMARKET_BASE_URL", raising=False)
    cfg = load_config(env, tournament_slug="cup")
    assert cfg.api_key == "abc" and cfg.base_url == "https://h/api/v1"
    assert cfg.tournament_slug == "cup"
    assert cfg.max_sets == 10          # parameters come from code, not the env file


def test_real_env_var_wins_over_file(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("SUPERMARKET_API_KEY=from-file\n")
    monkeypatch.setenv("SUPERMARKET_API_KEY", "from-env")
    assert load_config(env).api_key == "from-env"


def test_missing_key_exits(tmp_path, monkeypatch):
    monkeypatch.delenv("SUPERMARKET_API_KEY", raising=False)
    env = tmp_path / ".env"
    env.write_text("SUPERMARKET_API_KEY=replace-me\n")
    with pytest.raises(SystemExit):
        load_config(env)


# --- client --------------------------------------------------------------------------------

def scripted_transport(responses, seen):
    def transport(method, url, headers, body, timeout):
        seen.append((method, url, headers))
        return responses.pop(0)
    return transport


def test_client_retries_503_then_succeeds():
    seen, sleeps = [], []
    client = ApiClient("https://x/api/v1", "k", transport=scripted_transport(
        [(503, {"error": {"code": "SERVICE_UNAVAILABLE", "message": "busy"}}, {}),
         (200, {"ok": True}, {})], seen), sleep=sleeps.append)
    assert client.post("/orders/multi-leg", {"a": 1}) == {"ok": True}
    assert len(seen) == 2 and len(sleeps) == 1
    assert seen[0][2]["Authorization"] == "Bearer k"


def test_client_honours_retry_after_on_429():
    sleeps = []
    client = ApiClient("https://x", "k", transport=scripted_transport(
        [(429, {"error": {"code": "RATE_LIMITED", "message": "slow"}}, {"retry-after": "7"}),
         (200, {}, {})], []), sleep=sleeps.append)
    client.get("/markets")
    assert sleeps == [7.0]


def test_client_does_not_retry_validation_errors():
    seen = []
    client = ApiClient("https://x", "k", transport=scripted_transport(
        [(400, {"error": {"code": "VALIDATION_ERROR", "message": "bad tick"}}, {})], seen),
        sleep=lambda s: None)
    with pytest.raises(ApiError) as info:
        client.post("/orders", {})
    assert info.value.code == "VALIDATION_ERROR" and len(seen) == 1


def test_client_builds_query_without_none():
    seen = []
    client = ApiClient("https://x/api/v1/", "k",
                       transport=scripted_transport([(200, {}, {})], seen), sleep=lambda s: None)
    client.get("/markets", {"limit": 5, "cursor": None})
    assert seen[0][1] == "https://x/api/v1/markets?limit=5"


def test_client_in_flight_wait_is_configurable():
    sleeps = []
    client = ApiClient("https://x", "k", sleep=sleeps.append, in_flight_wait=5, transport=scripted_transport(
        [(409, {"error": {"code": "REQUEST_IN_FLIGHT", "message": "busy"}}, {}), (200, {"ok": 1}, {})], []))
    assert client.post("/orders/batch", {}) == {"ok": 1}
    assert sleeps == [5]
