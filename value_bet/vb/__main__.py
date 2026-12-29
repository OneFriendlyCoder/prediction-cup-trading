"""python3 -m vb discover | scan | run [--live] | status | kill | unkill"""
from __future__ import annotations

import argparse
import json
import logging
import sys
import tempfile
import time
from dataclasses import replace
from pathlib import Path

from .config import load_config


def _engine(args, live=False, scratch=False):
    from .engine import Engine
    cfg = load_config(tournament_slug=args.tournament)
    if scratch:          # a scan must not touch the real ledger or state
        tmp = Path(tempfile.mkdtemp(prefix="vb-scan-"))
        cfg = replace(cfg, db_path=tmp / "scan.sqlite", state_path=tmp / "state.json")
    return Engine(cfg, live=live)


def cmd_discover(args) -> int:
    eng = _engine(args)
    eng.tournament = __import__("arb.engine", fromlist=["resolve_tournament"]).resolve_tournament(
        eng.client, eng.cfg.tournament_slug)
    eng.markets = eng.load_markets()
    eng.discover()
    print(f"Mapped {len(eng.legs())} of {len(eng.markets)} legs to Kalshi.")
    for m in sorted(eng.unmapped(), key=lambda m: m["race"]):
        print(f"  unmapped: {m['race']} / {m['party']}")
    return 0


def cmd_scan(args) -> int:
    """One shadow cycle, printed: what the strategy sees right now (orders are simulated)."""
    eng = _engine(args, scratch=True)
    eng.setup()
    state = eng.cycle()
    print(f"bankroll {state['bankroll']:,.2f}  cash {state['cash']:,.2f}  "
          f"mapped {state['mapped_legs']}/{state['our_legs']}")
    print(f"{'edge':>7} {'need':>6}  {'race':40} {'party':18} {'kalshi':>7} {'ours bid/ask':>13}  status")
    for r in state["rows"][:args.top]:
        edges = [v for v in (r["edge_yes"], r["edge_no"]) if v is not None]
        best = max(edges) if edges else None
        side = "YES" if r["edge_yes"] is not None and best == r["edge_yes"] else "NO"
        print(f"{(best if best is not None else 0):+7.3f} {(r['need'] or 0):6.3f}  {r['race'][:40]:40} "
              f"{r['party'][:18]:18} {(r['fair'] or 0):7.3f} {str(r['bid']):>6}/{str(r['ask']):<6}  "
              f"{side} {'ok' if r['ok'] else r['reason']}"
              + (f" -> {r.get('decision')}: {r.get('decision_reason')}" if r.get("decision_reason") else ""))
    return 0


def cmd_run(args) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    eng = _engine(args, live=args.live)
    eng.run(once=args.once)
    return 0


def cmd_status(args) -> int:
    cfg = load_config(tournament_slug=args.tournament)
    try:
        s = json.loads(cfg.state_path.read_text())
    except FileNotFoundError:
        print("No state yet: the engine has not run.")
        return 1
    age = time.time() - s["updated_at"]
    print(f"{s['mode'].upper()} · updated {age:.0f}s ago · cycles {s['cycles']} · mapped {s['mapped_legs']}/{s['our_legs']}")
    print(f"P&L realized {s['pnl']['realized']:+.2f} · unrealized at bid {s['pnl']['unrealized_at_bid']:+.2f}"
          f" · expected at fair {s['pnl']['expected_at_fair']:+.2f}")
    for p in s["positions"]:
        print(f"  {p['race'][:40]:40} {p['party'][:18]:18} {p['side'].upper():3} {p['held']:>6} @ {p['avg_cost']:.3f}"
              f"  bid {p['bid']}  fair {p['fair'] and round(p['fair'], 3)}")
    if s.get("last_error"):
        print("last error:", s["last_error"])
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="vb", description=__doc__)
    parser.add_argument("--tournament", default=None)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("discover")
    p = sub.add_parser("scan")
    p.add_argument("--top", type=int, default=30)
    p = sub.add_parser("run")
    p.add_argument("--live", action="store_true", help="send real orders (default: shadow)")
    p.add_argument("--once", action="store_true")
    sub.add_parser("status")
    sub.add_parser("kill")
    sub.add_parser("unkill")
    args = parser.parse_args(argv)
    if args.cmd == "kill":
        load_config().kill_file.touch()
        print("KILL file set: the engine stops trading within 10 s.")
        return 0
    if args.cmd == "unkill":
        load_config().kill_file.unlink(missing_ok=True)
        print("KILL file removed.")
        return 0
    return {"discover": cmd_discover, "scan": cmd_scan, "run": cmd_run, "status": cmd_status}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
