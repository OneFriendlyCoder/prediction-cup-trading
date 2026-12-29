"""python3 -m nb run [--live] | status | kill | unkill"""
from __future__ import annotations

import argparse
import json
import logging
import sys
import time

from .config import load_config


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="nb", description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run")
    run.add_argument("--live", action="store_true", help="send real orders (default: shadow)")
    for name in ("status", "kill", "unkill"):
        sub.add_parser(name)
    args = parser.parse_args(argv)
    cfg = load_config()
    if args.cmd == "run":
        from .engine import Engine
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
        Engine(cfg, live=args.live).run()
    elif args.cmd == "kill":
        cfg.kill_file.write_text("paused\n")
        print("Paused: stories are still analyzed, no orders are sent.")
    elif args.cmd == "unkill":
        cfg.kill_file.unlink(missing_ok=True)
        print("Resumed.")
    else:
        s = json.loads(cfg.state_path.read_text())
        print(f"{s['mode'].upper()} · updated {time.time() - s['updated_at']:.0f}s ago · {s['stats']} · pnl {s['pnl']}")
        for st in s["stories"][:10]:
            print(f"  {time.strftime('%H:%M', time.localtime(st['seen_ts']))}  {st['title'][:70]:70}  -> {st['outcome'][:60]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
