import time
import nb  # noqa: F401  (puts arb_engine on sys.path)
from nb.config import NBConfig
from nb.llm import parse_json
from nb.news import match_races, parse_rss
from nb.races import Race, describe
from nb.strategy import exit_reason, signals, size

CFG = NBConfig(api_key="x", nvidia_api_key="y")

RSS = b"""<rss><channel>
<item><title>Cooper leads Whatley by 9 in new NC poll - WRAL</title><source>WRAL</source>
<pubDate>Fri, 09 Oct 2026 12:00:00 GMT</pubDate><description>&lt;a&gt;Cooper leads&lt;/a&gt;</description></item>
</channel></rss>"""


def race(name, codes=("D", "R")):
    q, pats = describe(name)
    return Race(name, legs=[{"exchange_id": c, "party": c, "code": c, "title": f"{c} wins {name}"} for c in codes],
                query=q, patterns=pats)


def test_parse_rss_strips_source_and_reads_time():
    [s] = parse_rss(RSS)
    assert s["title"] == "Cooper leads Whatley by 9 in new NC poll" and s["source"] == "WRAL"
    assert s["published_ts"] == 1791547200.0 and s["summary"] == "Cooper leads"


def test_matching_needs_state_and_office():
    nc_sen, nc_gov, tx15 = race("U.S. Senate North Carolina"), race("Governor of North Carolina"), race("U.S. House Texas District 15")
    races = [nc_sen, nc_gov, tx15, race("U.S. House")]
    assert match_races("North Carolina Senate race tightens", races) == [nc_sen]
    assert match_races("NC governor candidate says...", races) == []                 # abbreviation alone isn't enough
    assert match_races("De La Cruz trails in TX-15 poll", races) == [tx15]
    assert match_races("Texas's 15th congressional district flips", races) == [tx15]
    assert [r.name for r in match_races("Democrats favored to win control of the House", races)] == ["U.S. House"]
    pa = race("Governor of Pennsylvania")
    assert match_races("Former President Obama endorses Josh Shapiro in Pa. governor's race", [pa, nc_gov]) == [pa]
    assert match_races("N.C. Senate hopeful leads", races) == [nc_sen]


def blocks(before_d=0.60):
    return [{"leg": 1, "exchange_id": "d", "race": "R", "party": "D", "code": "D", "mid": 0.60, "bid": 0.59, "ask": 0.61, "before": before_d},
            {"leg": 2, "exchange_id": "r", "race": "R", "party": "R", "code": "R", "mid": 0.40, "bid": 0.39, "ask": 0.41, "before": 0.40}]


GOOD = {"fundamental": True, "novel": True, "already_priced": False, "confidence": 0.85,
        "affected": [{"leg": 1, "new_prob": 0.75}, {"leg": 2, "new_prob": 0.25}]}


def test_signals_buy_yes_on_the_winner_and_no_on_the_loser():
    sigs, why = signals(GOOD, blocks(), CFG)
    assert [(s.exchange_id, s.side, s.q, s.limit) for s in sigs] == [("d", "yes", 0.75, 0.73), ("r", "no", 0.75, 0.73)]


def test_signals_reject_weak_priced_or_contradictory_news():
    assert signals({**GOOD, "confidence": 0.5}, blocks(), CFG)[0] == []
    assert signals({**GOOD, "fundamental": False}, blocks(), CFG)[0] == []
    assert signals(GOOD, blocks(before_d=0.45), CFG)[0][0].exchange_id == "r"       # D already moved 0.45->0.60 of 0.75
    both_up = {**GOOD, "affected": [{"leg": 1, "new_prob": 0.75}, {"leg": 2, "new_prob": 0.55}]}
    assert signals(both_up, blocks(), CFG)[0] == []
    no_hist = blocks(); no_hist[0]["before"] = None
    assert [s.exchange_id for s in signals(GOOD, no_hist, CFG)[0]] == ["r"]


def test_size_caps():
    s = signals(GOOD, blocks(), CFG)[0][0]                                            # q 0.75, limit 0.73
    qty, why = size(s, 100_000, 50_000, 0, 0, 0, CFG)
    assert why == "sized by kelly" and qty == int(0.125 * (0.75 - 0.73) / 0.27 * 100_000 // 0.73)   # 926 < 1,000 cap
    assert size(s, 100_000, 600, 0, 0, 0, CFG) == (int(100 // 0.73), "sized by cash")
    assert size(s, 100_000, 50_000, 0, 0, 5_000, CFG) == (0, "no room: party tilt")


def test_exit_rules():
    now = time.time()
    pos = {"avg_cost": 0.60, "target": 0.75, "opened_ts": now - 600}
    assert exit_reason(pos, 0.74, [], now, CFG).startswith("target")
    assert exit_reason(pos, 0.55, [], now, CFG).startswith("stop")
    assert exit_reason(pos, 0.65, [], now, CFG) is None
    flat = [(now - m * 60, 0.66) for m in range(0, 25, 5)]
    assert exit_reason({**pos, "opened_ts": now - 3600}, 0.65, flat, now, CFG).startswith("stable")
    assert exit_reason({**pos, "opened_ts": now - 5 * 3600}, 0.65, [], now, CFG).startswith("time")


def test_parse_json_tolerates_fences():
    assert parse_json('```json\n{"fundamental": false, "affected": []}\n```') == {"fundamental": False, "affected": []}


# ---- fades ------------------------------------------------------------------------------
from dataclasses import replace as _replace
from nb.strategy import confirm_spike, detect_spike, fade_signal


def test_detect_spike_needs_a_big_move_within_the_lookback():
    now = 10_000.0
    flat = [(now - 900 + i * 20, 0.40) for i in range(30)]
    assert detect_spike(flat + [(now, 0.43)], now, CFG) is None                       # 3 pts: not a spike
    ref, cur, move = detect_spike(flat + [(now, 0.48)], now, CFG)
    assert (ref, cur, round(move, 3)) == (0.40, 0.48, 0.08)
    assert detect_spike([(now - 60, 0.40), (now, 0.50)], now, CFG) is None           # not enough history yet


def test_confirm_spike_needs_calm_before_and_real_volume():
    now = 100_000.0
    calm = [{"t": now - 60 * m, "close": 0.40, "volume": 10} for m in range(15, 80, 5)]
    move = [{"t": now - 60 * m, "close": 0.48, "volume": 150} for m in range(0, 4)]
    assert confirm_spike(calm + move, now, CFG)[0]
    assert not confirm_spike([{**c, "close": 0.30 + (i % 2) * 0.1} for i, c in enumerate(calm)] + move, now, CFG)[0]
    assert "traded" in confirm_spike(calm + [{**m, "volume": 10} for m in move], now, CFG)[1]


def test_fade_signal_bets_on_reversal_with_partial_target():
    leg = {"exchange_id": "x", "race": "R", "party": "D", "code": "D"}
    sig, _ = fade_signal(leg, ref=0.40, move=0.10, bid=0.49, ask=0.51, cfg=CFG)       # rose 0.40 -> 0.50
    assert sig.side == "no" and sig.q == 0.60 and sig.price == 0.51 and sig.limit == 0.58
    assert sig.target == 0.56                                                         # 60% retrace: NO 0.50 -> 0.56
    sig, _ = fade_signal(leg, ref=0.40, move=-0.10, bid=0.29, ask=0.31, cfg=CFG)      # fell: buy YES back toward 0.40
    assert sig.side == "yes" and sig.price == 0.31 and sig.target == 0.36
    assert fade_signal(leg, ref=0.40, move=0.06, bid=0.40, ask=0.46, cfg=CFG)[0] is None   # NO at 0.60 leaves no room


def test_fade_size_uses_fade_caps():
    fade_cfg = _replace(CFG, max_per_trade=CFG.fade_max_per_trade, max_per_race=CFG.fade_max_per_race, max_open=CFG.fade_max_open)
    sig, _ = fade_signal({"exchange_id": "x", "race": "R", "party": "D", "code": "D"}, 0.40, -0.15, 0.24, 0.26, CFG)
    assert size(sig, 100_000, 50_000, 0, 0, 0, fade_cfg)[1] == "sized by kelly"      # 1/8 Kelly on (q - limit) = 403
    qty, why = size(sig, 200_000, 50_000, 0, 0, 0, fade_cfg)
    assert why == "sized by per trade" and qty == int(500 // sig.limit)
