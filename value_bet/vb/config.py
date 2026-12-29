"""Value-bet settings. Every parameter lives here; the env file holds only key + base URL."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from . import ARB_ENGINE, CUP, MARKET_MAKER, ROOT
from arb.config import DEFAULT_BASE_URL, load_env_file

DATA = ROOT / "data"


@dataclass(frozen=True)
class VBConfig:
    api_key: str
    base_url: str = DEFAULT_BASE_URL
    tournament_slug: str | None = None

    # ---- Kalshi (public market data, no key needed) -------------------------------------
    kalshi_base: str = "https://api.elections.kalshi.com/trade-api/v2"
    discover_every_s: float = 6 * 3600    # re-map Kalshi events to our races
    cycle_s: float = 60.0                 # one scan of every mapped leg

    # ---- Fair value ---------------------------------------------------------------------
    max_kalshi_spread: float = 0.06       # ignore a Kalshi leg quoted wider than this
    min_kalshi_volume: float = 2000.0     # contracts traded (lifetime) before we trust the price
    max_overround: float = 0.10           # |sum of mids - 1| above this: the event is mis-quoted
    tail_floor: float = 0.02              # never treat anything as < 2% or > 98% likely

    # ---- Entry --------------------------------------------------------------------------
    min_edge: float = 0.04                # side-price edge needed, plus half the Kalshi spread
    max_price: float = 0.97               # never pay more than this for a share
    min_order_qty: int = 5
    min_order_cost: float = 5.0
    max_orders_per_cycle: int = 4

    # ---- Sizing -------------------------------------------------------------------------
    kelly_fraction: float = 0.25          # quarter Kelly
    max_race_fraction: float = 0.05       # cost in one race <= 5% of bankroll
    max_total_fraction: float = 0.40      # all value bets together <= 40% of bankroll
    max_party_tilt_fraction: float = 0.15 # |cost betting on D - cost betting on R| <= 15% of bankroll
    cash_reserve_fraction: float = 0.20   # never spend the last 20% of cash (arb engine needs it)

    # ---- Resting orders and exits -------------------------------------------------------
    rest_s: float = 600.0                 # a resting buy is cancelled after 10 min, then re-planned
    exit_edge: float = 0.01               # sell when someone pays >= fair + 1 point
    take_profit: bool = True              # False = always hold to settlement

    # ---- Plumbing -----------------------------------------------------------------------
    reads_per_minute: int = 30            # API key is shared with the arb engine (limit 100)
    writes_per_minute: int = 10
    details_cache: Path = ARB_ENGINE / "data" / "market_details.json"
    mm_state: Path = MARKET_MAKER / "data" / "mm_state.json"
    db_path: Path = DATA / "vb.sqlite"
    state_path: Path = DATA / "vb_state.json"
    mapping_path: Path = DATA / "mapping.json"
    kill_file: Path = ROOT / "KILL"


def load_config(env_file: str | Path | None = None, tournament_slug: str | None = None) -> VBConfig:
    path = Path(env_file or os.environ.get("ARB_ENV_FILE") or CUP / ".env").expanduser()
    values = load_env_file(path)
    key = os.environ.get("SUPERMARKET_API_KEY") or values.get("SUPERMARKET_API_KEY")
    if not key or key.lower().startswith("replace"):
        raise SystemExit(f"SUPERMARKET_API_KEY is not set. Add it to {path}")
    base = os.environ.get("SUPERMARKET_BASE_URL") or values.get("SUPERMARKET_BASE_URL") or DEFAULT_BASE_URL
    return VBConfig(api_key=key, base_url=base.rstrip("/"), tournament_slug=tournament_slug)
