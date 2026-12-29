"""CLI: python -m arb <command>

  check      verify the API key, tournament and balance
  groups     list race groups (one binary market per party) with live bid/ask sums
  scan       paper mode: detect and log opportunities, never trade
  run        with --live: detect AND trade (without --live it behaves like scan)

Trading parameters are the Config defaults in arb/config.py; the env file holds only
SUPERMARKET_API_KEY and SUPERMARKET_BASE_URL.
  kill       create the kill file and cancel every open order in the tournament
  unkill     remove the kill file
  report     summary of the ledger
  dashboard  local web dashboard of trades, positions and P&L (http://127.0.0.1:8765)
"""
from __future__ import annotations

import argparse
import json
import logging
import sys

from .client import ApiClient, ApiError
from .config import load_config
from .engine import Engine, resolve_tournament
from .ledger import Ledger
from .books import fetch_quotes
from .detector import top_of_book_edges
from .groups import discover_groups
from .models import ALL_NO, ALL_YES


def build(args):
    cfg = load_config(args.env_file, tournament_slug=args.tournament)
    client = ApiClient(
        cfg.base_url,
        cfg.api_key,
        reads_per_minute=cfg.reads_per_minute,
        writes_per_minute=cfg.writes_per_minute,
        timeout=cfg.timeout_seconds,
    )
    return cfg, client


def cmd_check(args) -> int:
    cfg, client = build(args)
    account = client.get("/account")
    print(f"env file    : {cfg.env_file}")
    print(f"base url    : {cfg.base_url}")
    print(f"account     : {account.get('username')} (id {account.get('id')})")
    tournament = resolve_tournament(client, cfg.tournament_slug)
    detail = client.get(f"/tournaments/{tournament['slug']}")
    print(f"tournament  : {detail.get('name')} [{detail.get('slug')}] id={detail.get('id')}")
    print(f"status      : {detail.get('status')}  {detail.get('startDate')} -> {detail.get('endDate')}")
    print(f"balance     : {detail.get('myBalance')} {detail.get('currencyName')} "
          f"(initial {detail.get('initialBalance')}, pending enrolment: {detail.get('isPendingEnrolment')})")
    print(f"parameters  : min_edge={cfg.min_edge} min_profit={cfg.min_profit} "
          f"depth_fraction={cfg.depth_fraction} max_sets={cfg.max_sets} "
          f"max_fraction={cfg.max_fraction} cash_buffer={cfg.cash_buffer} "
          f"repair_loss_cap={cfg.repair_loss_cap}")
    return 0


def cmd_groups(args) -> int:
    cfg, client = build(args)
    tournament = resolve_tournament(client, cfg.tournament_slug)
    tournament_id = str(tournament["id"])
    groups, skipped = discover_groups(client, cfg, tournament_id)
    quotes = fetch_quotes(client, [e for g in groups for e in g.exchange_ids], tournament_id)

    def fmt(value):
        return "  -  " if value is None else f"{value:.3f}"

    rows = []
    for group in groups:
        bids = [quotes[e].bid if e in quotes else None for e in group.exchange_ids]
        asks = [quotes[e].ask if e in quotes else None for e in group.exchange_ids]
        sum_bid = None if None in bids else sum(bids)
        sum_ask = None if None in asks else sum(asks)
        no_edge = top_of_book_edges(group, quotes).get(ALL_NO)
        rows.append((no_edge if no_edge is not None else -9, group, sum_bid, sum_ask))
    rows.sort(key=lambda row: -row[0])

    print(f"{len(groups)} race groups (sorted by all_no edge = sum of YES bids - 1; trades at >= {cfg.min_edge})\n")
    print(f"{'group':<26} {'race':<34} {'legs':>4} {'sumBid':>7} {'sumAsk':>7} {'noEdge':>7}  kinds")
    for no_edge, group, sum_bid, sum_ask in rows:
        flag = " <== ARB" if no_edge >= cfg.min_edge - 1e-9 else ""
        print(f"{group.group_id:<26} {group.label[:34]:<34} {len(group.legs):>4} {fmt(sum_bid):>7} "
              f"{fmt(sum_ask):>7} {fmt(None if no_edge == -9 else no_edge):>7}  "
              f"{','.join(group.allowed_kinds())}{flag}")
        if args.verbose:
            for leg in group.legs:
                q = quotes.get(leg.exchange_id)
                print(f"{'':<28}{leg.party:<20} market {leg.market_id:<5} exch {leg.exchange_id:<5} "
                      f"bid {fmt(q.bid if q else None)} ask {fmt(q.ask if q else None)}")
    if ALL_YES in {k for g in groups for k in g.allowed_kinds()}:
        print("\nall_yes is enabled for the groups listed in Config.exhaustive_groups.")
    print(f"\nSkipped: {len(skipped)}")
    for key, reason in skipped:
        print(f"  {key}: {reason}")
    return 0


def cmd_scan(args, live: bool) -> int:
    cfg, client = build(args)
    engine = Engine(cfg, client, Ledger(cfg.db_path))
    try:
        engine.unwind_only = bool(getattr(args, "unwind_only", False))
        engine.run(live=live, once=args.once)
    except KeyboardInterrupt:
        print("\nstopped")
    return 0


def cmd_kill(args) -> int:
    cfg, client = build(args)
    cfg.kill_file.parent.mkdir(parents=True, exist_ok=True)
    cfg.kill_file.write_text("kill switch active\n")
    print(f"kill file created: {cfg.kill_file}")
    tournament = resolve_tournament(client, cfg.tournament_slug)
    response = client.post("/orders/cancel-all", {"tournamentId": str(tournament["id"])})
    print(f"cancelled open orders: {response.get('cancelled')}")
    return 0


def cmd_unkill(args) -> int:
    cfg, _ = build(args)
    if cfg.kill_file.exists():
        cfg.kill_file.unlink()
        print(f"kill file removed: {cfg.kill_file}")
    else:
        print("kill file not present")
    return 0


def cmd_dashboard(args) -> int:
    from .dashboard import serve
    cfg, client = build(args)
    serve(cfg, client, port=args.port)
    return 0


def cmd_report(args) -> int:
    cfg, _ = build(args)
    print(json.dumps(Ledger(cfg.db_path).summary(), indent=2, default=str))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m arb", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--env-file", help="path to env file (default: ../.env)")
    parser.add_argument("--tournament", help="tournament slug (default: auto-detect)")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check")
    sub.add_parser("groups")
    scan = sub.add_parser("scan")
    scan.add_argument("--once", action="store_true", help="run a single cycle")
    run = sub.add_parser("run")
    run.add_argument("--live", action="store_true", help="actually send orders")
    run.add_argument("--once", action="store_true", help="run a single cycle")
    run.add_argument("--unwind-only", action="store_true",
                     help="never buy new sets; only auto-unwind sets that beat holding")
    sub.add_parser("kill")
    sub.add_parser("unkill")
    sub.add_parser("report")
    dash = sub.add_parser("dashboard")
    dash.add_argument("--port", type=int, default=8765)
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    try:
        return dispatch(args)
    except ApiError as exc:
        print(f"API error: {exc}", file=sys.stderr)
        if exc.details:
            print(f"details: {exc.details}", file=sys.stderr)
        return 2


def dispatch(args) -> int:
    if args.command == "check":
        return cmd_check(args)
    if args.command == "groups":
        return cmd_groups(args)
    if args.command == "scan":
        return cmd_scan(args, live=False)
    if args.command == "run":
        if not args.live:
            print("run without --live behaves like scan (paper).")
        return cmd_scan(args, live=args.live)
    if args.command == "kill":
        return cmd_kill(args)
    if args.command == "unkill":
        return cmd_unkill(args)
    if args.command == "report":
        return cmd_report(args)
    if args.command == "dashboard":
        return cmd_dashboard(args)
    return 1


if __name__ == "__main__":
    sys.exit(main())
