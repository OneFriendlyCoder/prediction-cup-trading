"""CLI: python3 -m mm <command>   (run from predictions-cup/market_maker)

  run           SHADOW mode (default): compute quotes, simulate fills from the tape, send nothing
  run --live    LIVE mode: place real quotes (refuses to start if the arb engine is running)
  status        print the latest state (from data/mm_state.json)
  books         rebuild the market maker's positions + cash from exchange fills (no trading),
                print them and update the state file (so the dashboard can split the account)
  kill          create the KILL file (the engine cancels all quotes and stops within ~1 s)
  unkill        remove the KILL file
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import signal
import sys
import time

from .config import DATA, load_config


def cmd_run(args) -> int:
    from .engine import MarketMaker
    cfg = load_config(args.env_file, args.tournament)
    DATA.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        handlers=[logging.FileHandler(cfg.log_path), logging.StreamHandler(sys.stdout)],
                        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    if args.live and cfg.kill_file.exists():
        print(f"KILL file present ({cfg.kill_file}); run `python3 -m mm unkill` first.")
        return 1

    async def main() -> None:
        task = asyncio.current_task()
        assert task is not None
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, task.cancel)       # graceful: cancel quotes, then exit
        try:
            await MarketMaker(cfg, live=args.live).run()
        except asyncio.CancelledError:
            pass

    asyncio.run(main())
    return 0


def cmd_status(args) -> int:
    cfg = load_config(args.env_file)
    try:
        s = json.loads(cfg.state_path.read_text())
    except FileNotFoundError:
        print("No state yet: has the market maker been started?")
        return 1
    age = time.time() - s["updated_at"]
    alive = s["status"].upper() if age < 15 else f"NOT UPDATING ({age:.0f}s): process stopped?"
    p = s["pnl"]
    print(f"Market maker {alive} | mode {s['mode'].upper()} | fills {s['fills_total']} | "
          f"P&L {p['total']:+.2f} (spread {p['spread']:+.2f}, inventory {p['inventory']:+.2f}) | "
          f"writes/min {s['writes_last_min']}")
    if s.get("stop_reason"):
        print(f"Stopped: {s['stop_reason']}")
    for leg in s["legs"]:
        q = f"{leg['bid_size']} @ {leg['bid']} / {leg['ask_size']} @ {leg['ask']}" if (leg["bid"] or leg["ask"]) else "no quotes"
        print(f"  {str(leg['race'])[:30]:<31}{str(leg['party'])[:12]:<13} book {leg['best_bid']}/{leg['best_ask']} "
              f"fair {leg['fair']}  ours {q}  pos {leg['pos']:+d}  P&L {leg['pnl']:+.2f}  {', '.join(leg['flags'])}"
              f"  {leg['reason'] if leg['reason'] != 'ok' else ''}")
    return 0


def cmd_books(args) -> int:
    from arb.engine import resolve_tournament
    from .engine import MarketMaker
    from .ledger import write_state
    cfg = load_config(args.env_file)
    eng = MarketMaker(cfg, live=False)

    async def rebuild():
        eng.tournament = await asyncio.to_thread(resolve_tournament, eng.client, cfg.tournament_slug)
        return await eng.rebuild_books()

    books = asyncio.run(rebuild())
    eng.apply_books(books, log_diffs=False)
    tid = str(eng.tournament["id"])
    held = [ex for ex, p in books.pos.items() if p]
    mids, titles = {}, {}
    if held:
        for d in eng.client.get("/exchanges/prices", {"ids": ",".join(held), "tournamentId": tid})["data"]:
            b, a = d.get("bestBid"), d.get("bestAsk")
            mids[str(d["exchangeId"])] = (b + a) / 2 if b is not None and a is not None else None
        for p in eng.client.get(f"/tournaments/{eng.tournament['slug']}/portfolio/positions")["positions"]:
            titles[str(p["exchangeId"])] = p["marketTitle"]
    # Names for every leg (closed ones too), from the recorder's market list if available.
    try:
        import sqlite3
        conn = sqlite3.connect(f"file:{cfg.recorder_db}?mode=ro", uri=True)
        for ex, title in conn.execute("SELECT exchange_id, title FROM markets"):
            titles.setdefault(str(ex), title)
    except sqlite3.Error:
        pass
    total = 0.0
    print(f"Market-maker books rebuilt from {len(books.fill_ids)} exchange fills since {cfg.mm_epoch}")
    print(f"{'exch':>5} {'fills':>5} {'position':>9} {'realized':>9} {'unrealized':>11} {'total':>8}  market")
    for ex in sorted(set(books.pos) | set(books.yes_cash)):
        pos, mid = books.pos.get(ex, 0), mids.get(ex)
        realized = books.realized.get(ex, 0.0)
        unreal = sum(lot[0] * ((mid or 0) - lot[1]) for lot in books.lots.get(ex, [])) if pos else 0.0
        total += realized + unreal
        print(f"{ex:>5} {books.fills.get(ex, 0):>5} {pos:>+9} {realized:>+9.3f} {unreal:>+11.3f} "
              f"{realized + unreal:>+8.3f}  {titles.get(ex, ex)}")
    if books.closed:
        print(f"\nClosed trades ({len(books.closed)}), each sale matched to its buy (or buy to its sale), oldest first:")
        print(f"  {'closed at':<9} {'market':<36} {'trade':<6} {'qty':>4} {'open':>6} {'close':>6} {'gain':>7}")
        for c in books.closed:
            name = titles.get(c["exchange_id"], c["exchange_id"])
            name = name.replace("Will the ", "").replace(" win the ", " / ").rstrip("?")[:36]
            when = time.strftime("%H:%M:%S", time.localtime(c["closed_at"])) if c["closed_at"] else "-"
            trade = "buy>sell" if c["direction"] == "long" else "sell>buy"
            print(f"  {when:<9} {name:<36} {trade:<6} {c['qty']:>4.0f} {c['open_price']:>6.3f} "
                  f"{c['close_price']:>6.3f} {c['gain']:>+7.3f}")
    print(f"\nRealized (closed round trips):      {books.total_realized():+.3f}")
    print(f"Unrealized (open positions at mid): {books.unrealized(mids):+.3f}")
    print(f"Total market-maker P&L:             {total:+.3f}")

    # Merge into the state file so the dashboard's reconciliation uses these numbers.
    try:
        state = json.loads(cfg.state_path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        state = {"status": "stopped", "mode": "-", "legs": [], "history": {}, "recent_fills": [], "events": [],
                 "sockets": [], "config": {}, "started_at": time.time(), "fills_total": 0, "gross_inventory": 0,
                 "writes_last_min": 0, "refreshes": 0, "order_errors": 0, "last_error": "", "cash_probe": {},
                 "stop_reason": "", "tournament": eng.tournament.get("slug")}
    state["accounting"] = {
        "owned": {ex: p for ex, p in books.pos.items() if p},
        "yes_cash": round(books.total_yes_cash(), 4), "platform_cash": round(books.platform_cash(), 4),
        "rebuilt_at": time.time(), "rebuilt_fills": len(books.fill_ids), "pending_fills": 0, "since": cfg.mm_epoch,
        "realized": round(books.total_realized(), 4), "unrealized": round(books.unrealized(mids), 4),
    }
    pnl_block = state.get("pnl") or {}
    pnl_block.update({"total": round(total, 4), "loss_stop": -cfg.loss_stop})
    pnl_block.setdefault("spread", 0.0)
    pnl_block["inventory"] = round(total - pnl_block["spread"], 4)
    state["pnl"] = pnl_block
    state["gross_inventory"] = sum(abs(p) for p in books.pos.values())
    state["fills_total"] = len(books.fill_ids)
    if state.get("status") == "running":
        state["status"] = "stopped"
    write_state(cfg.state_path, state)
    print(f"State file updated: {cfg.state_path}")
    return 0


def cmd_kill(args) -> int:
    cfg = load_config(args.env_file)
    cfg.kill_file.write_text("kill\n")
    print(f"KILL file created: {cfg.kill_file}. The engine cancels its quotes and stops within ~1 s.")
    return 0


def cmd_unkill(args) -> int:
    cfg = load_config(args.env_file)
    if cfg.kill_file.exists():
        cfg.kill_file.unlink()
        print("KILL file removed.")
    else:
        print("No KILL file.")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m mm", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--env-file", help="env file (default: predictions-cup/.env)")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run")
    run.add_argument("--live", action="store_true", help="place real orders (default: shadow)")
    run.add_argument("--tournament", help="tournament slug (default: auto-detect)")
    for name in ("status", "books", "kill", "unkill"):
        sub.add_parser(name)
    args = parser.parse_args(argv)
    return {"run": cmd_run, "status": cmd_status, "books": cmd_books, "kill": cmd_kill,
            "unkill": cmd_unkill}[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
