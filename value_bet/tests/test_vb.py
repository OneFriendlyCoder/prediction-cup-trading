import vb  # noqa: F401  (puts arb_engine on sys.path)
from arb.models import ExchangeBook, Level
from vb.config import VBConfig
from vb.ledger import Ledger
from vb.mapping import build_mapping, compute_fair, leg_tickers, race_of_event
from vb.strategy import Exposure, entry_signal, exit_signal, kelly, lean, size_order

CFG = VBConfig(api_key="x")


def mk(ticker, bid, ask, vol=10000, sub=""):
    return {"ticker": ticker, "yes_bid_dollars": str(bid), "yes_ask_dollars": str(ask),
            "volume_fp": str(vol), "yes_sub_title": sub}


def ev(et, title, markets):
    return {"event_ticker": et, "title": title, "markets": markets}


def test_race_names():
    assert race_of_event(ev("SENATETX-26", "Texas Senate winner?", [])) == ("U.S. Senate Texas", "party")
    assert race_of_event(ev("HOUSETX15-26", "TX-15 House winner?", [])) == ("U.S. House Texas District 15", "party")
    assert race_of_event(ev("GOVPARTYFL-26", "Florida Governor winner?", [])) == ("Governor of Florida", "party")
    assert race_of_event(ev("KXGOVPARTYAK-26", "Alaska Governor winner? (Party)", [])) == ("Governor of Alaska", "party")
    assert race_of_event(ev("CONTROLS-2026", "Which party will win the U.S. Senate?", [])) == ("U.S. Senate", "party")
    assert race_of_event(ev("KXNHSENGOVCOMBO-26NOV", "New Hampshire Governor-Senate combo", []))[1] == "combo"
    assert race_of_event(ev("SENATEWI-28", "Wisconsin Senate winner? (2028)", [])) is None
    assert race_of_event(ev("GOVPARTYKS-27", "Kansas Governor winner?", [])) == ("Governor of Kansas", "party")
    assert race_of_event(ev("SENATEKS-27", "Kansas Senate winner?", [])) is None          # only governors
    assert race_of_event({**ev("GOVPARTYNH-28", "New Hampshire Governor winner?", []), "sub_title": "In 2026"}) \
        == ("Governor of New Hampshire", "party")
    assert race_of_event({**ev("GOVPARTYIN-28", "Indiana Governor winner?", []), "sub_title": "In 2028"}) is None
    assert race_of_event(ev("KXGOVCA-26", "California Governor winner? (Person)", [])) is None


def test_party_event_fair_is_devigged_mid():
    e = ev("SENATETX-26", "Texas Senate winner?", [mk("SENATETX-26-R", 0.37, 0.38), mk("SENATETX-26-D", 0.63, 0.64)])
    m = build_mapping([e])["U.S. Senate Texas"]
    prices = {x["ticker"]: x for x in e["markets"]}
    f = compute_fair(m, "D", prices, CFG)
    assert f.ok and abs(f.prob - 0.635 / 1.01) < 1e-4


def test_independent_and_combo():
    e = ev("SENATENE-26", "Nebraska Senate winner?", [mk("SENATENE-26-R", 0.72, 0.73), mk("SENATENE-26-D", 0.001, 0.008),
                                                      mk("SENATENE-26-DOSB", 0.27, 0.28)])
    m = build_mapping([e])["U.S. Senate Nebraska"]
    assert leg_tickers(m, "I") == ["SENATENE-26-DOSB"]
    c = ev("KXKSSENGOVCOMBO-26NOV", "Kansas Governor-Senate combo",
           [mk("KXKSSENGOVCOMBO-26NOV-DEMDEM", 0.14, 0.16), mk("KXKSSENGOVCOMBO-26NOV-DEMREP", 0.06, 0.09),
            mk("KXKSSENGOVCOMBO-26NOV-REPDEM", 0.19, 0.22), mk("KXKSSENGOVCOMBO-26NOV-REPREP", 0.55, 0.57)])
    cm = build_mapping([c])["Governor of Kansas"]
    prices = {x["ticker"]: x for x in c["markets"]}
    f = compute_fair(cm, "D", prices, CFG)
    total = 0.15 + 0.075 + 0.205 + 0.56
    assert abs(f.prob - (0.15 + 0.075) / total) < 1e-4


def test_wide_or_thin_kalshi_is_not_ok():
    e = ev("HOUSEX-26", "WI-01 House winner?", [mk("HOUSEX-26-D", 0.2, 0.4), mk("HOUSEX-26-R", 0.6, 0.8)])
    m = build_mapping([e])["U.S. House Wisconsin District 1"]
    f = compute_fair(m, "D", {x["ticker"]: x for x in e["markets"]}, CFG)
    assert not f.ok and "spread" in f.reason


BOOK = ExchangeBook("1", None, bids=[Level(0.75, 50)], asks=[Level(0.78, 30), Level(0.80, 100), Level(0.83, 100)])


def test_entry_yes_when_underpriced():
    e = entry_signal(BOOK, 0.86, 0.01, CFG)            # need 0.045, limit floor(0.815) = 0.815
    assert e.side == "yes" and e.best == 0.78 and e.limit == 0.815 and e.avail == 130


def test_entry_no_when_overpriced():
    e = entry_signal(BOOK, 0.68, 0.01, CFG)            # NO fair 0.32, NO price 1-0.75 = 0.25
    assert e.side == "no" and abs(e.best - 0.25) < 1e-9 and e.limit == 0.275


def test_no_entry_inside_threshold():
    assert entry_signal(BOOK, 0.80, 0.01, CFG) is None


def test_kelly_and_caps():
    assert abs(kelly(0.6, 0.5) - 0.2) < 1e-9
    e = entry_signal(BOOK, 0.86, 0.01, CFG)
    qty, why = size_order(e, 100_000, 90_000, Exposure(), "R", "1", "D", CFG)
    # quarter Kelly: 0.25 * (0.86-0.815)/(1-0.815) = 6.1% > race cap 5% -> race cap binds
    assert "race cap" in why and qty == int(5000 / 0.815)
    exp = Exposure(); exp.add("other", "9", "yes", "D", 14_000)
    qty, why = size_order(e, 100_000, 90_000, exp, "R", "1", "D", CFG)
    assert "party tilt" in why and qty == int(1000 / 0.815)


def test_lean():
    assert lean("D", "yes") == "D" and lean("R", "no") == "D" and lean("R", "yes") == "R" and lean("I", "yes") is None


def test_exit_when_bids_reach_fair():
    book = ExchangeBook("1", None, bids=[Level(0.90, 10), Level(0.87, 40)], asks=[Level(0.92, 5)])
    assert exit_signal(book, 0.88, "yes", 100, CFG) == (10, 0.89)
    assert exit_signal(book, 0.95, "yes", 100, CFG) is None


def test_ledger_positions(tmp_path):
    led = Ledger(tmp_path / "x.sqlite")
    base = dict(mode="shadow", exchange_id="1", race="R", party="Democratic Party", side="yes",
                limit_price=0.5, fair=0.6, edge=0.1, status="closed", closed_ts=1)
    led.add_order(order_id="a", ts=1, action="buy", qty=10, filled=10, avg_price=0.5, **base)
    led.add_order(order_id="b", ts=2, action="sell", qty=4, filled=4, avg_price=0.6, **base)
    p = led.positions("shadow")[("1", "yes")]
    assert p["held"] == 6 and abs(p["realized"] - 0.4) < 1e-9 and abs(p["avg_cost"] - 0.5) < 1e-9


def test_kalshi_urls():
    from vb.mapping import kalshi_urls
    ev_url, series_url = kalshi_urls({"event": "SENATETX-26", "title": "Texas Senate winner?", "series": "SENATETX"})
    assert ev_url == "https://kalshi.com/markets/senatetx/texas-senate-winner/senatetx-26"
    assert series_url == "https://kalshi.com/markets/senatetx"
    assert kalshi_urls({"event": "KXHOUSERACE-WI08-26", "title": None})[1] == "https://kalshi.com/markets/kxhouserace"


def test_party_event_beats_combo_for_the_same_race():
    combo = ev("KXKSSENGOVCOMBO-26NOV", "Kansas Governor-Senate combo",
               [mk("KXKSSENGOVCOMBO-26NOV-DEMDEM", 0.14, 0.16), mk("KXKSSENGOVCOMBO-26NOV-REPREP", 0.55, 0.57)])
    party = ev("GOVPARTYKS-27", "Kansas Governor winner?", [mk("GOVPARTYKS-27-D", 0.27, 0.28, 100),
                                                            mk("GOVPARTYKS-27-R", 0.72, 0.74, 100)])
    assert build_mapping([combo, party])["Governor of Kansas"]["event"] == "GOVPARTYKS-27"
