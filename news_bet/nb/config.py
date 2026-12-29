"""News-bet settings. Every parameter lives here; the env file holds only keys and base URLs."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from . import ARB_ENGINE, CUP, ROOT
from arb.config import DEFAULT_BASE_URL, load_env_file

DATA = ROOT / "data"


@dataclass(frozen=True)
class NBConfig:
    api_key: str
    nvidia_api_key: str
    base_url: str = DEFAULT_BASE_URL
    tournament_slug: str | None = None

    # ---- LLM (NVIDIA, OpenAI-compatible chat API) ---------------------------------------
    nvidia_base: str = "https://integrate.api.nvidia.com/v1"
    model: str = "nvidia/nemotron-3-super-120b-a12b"   # ~0.6 s per call with thinking off
    llm_timeout_s: float = 30.0

    # ---- News --------------------------------------------------------------------------
    query_every_s: float = 3.0            # one news search per tick, rotating over races
    max_story_age_min: float = 30.0       # older stories are already priced
    context_headlines: int = 6            # other recent headlines on the race, sent to the model

    # ---- Decision rules (after the model) ----------------------------------------------
    min_confidence: float = 0.70
    min_gap: float = 0.05                 # |model probability - our mid| needed to trade
    max_anticipated: float = 0.5          # skip if the price already moved this share of the gap
    entry_margin: float = 0.02            # pay at most model probability - this

    # ---- Exits -------------------------------------------------------------------------
    target_band: float = 0.02             # exit when the bid is within this of the model probability
    stop_loss: float = 0.05               # exit when the bid falls this far below our entry
    stable_window_min: float = 20.0       # exit when the mid stayed within stable_range for this long
    stable_range: float = 0.01
    max_hold_h: float = 4.0

    # ---- Capital and risk --------------------------------------------------------------
    kelly_fraction: float = 0.125         # 1/8 Kelly: the model's probability is an estimate
    max_per_trade: float = 1000.0
    max_per_race: float = 2000.0
    max_open: float = 10000.0             # the strategy's pool
    max_party_tilt: float = 5000.0        # |cost betting on D - cost betting on R|
    min_cash: float = 500.0               # never spend the account below this
    daily_loss_stop: float = 1000.0       # realized + open loss today beyond this pauses entries
    max_markets_per_story: int = 2
    high_impact: float = 0.10             # flag stories the model says move a market >= 10 points

    # ---- Fades: bet on reversal of spikes that no news explains ------------------------
    fade_enabled: bool = True
    fade_lookback_min: float = 10.0       # a spike = mid moved fade_min_move within this window
    fade_min_move: float = 0.06
    fade_max_spread: float = 0.04         # skip quotes too wide to trust
    fade_pre_window_min: float = 90.0     # before the spike the price must have been stable ...
    fade_max_pre_range: float = 0.04      # ... within this range (1-minute closes)
    fade_min_volume: float = 200.0        # shares actually traded during the spike (not a quote flicker)
    fade_linked_share: float = 0.5        # other leg moved >= this share of the spike the other way: repriced
    fade_news_hours: float = 3.0          # headlines checked for a fundamental explanation
    fade_retrace: float = 0.6             # target: this share of the spike retraced
    fade_entry_margin: float = 0.02       # buy only if the price leaves this much below the pre-spike level
    fade_stop: float = 0.04               # exit if it moves this much further against us
    fade_stable_min: float = 30.0         # exit if the new level holds this long (the move was real)
    fade_max_hold_h: float = 2.0
    fade_cooldown_min: float = 60.0       # one fade per market per hour
    fade_max_per_cycle: int = 2           # spikes checked per price refresh (each costs ~2 reads + 1 search)
    fade_max_per_trade: float = 500.0
    fade_max_per_race: float = 1000.0
    fade_max_open: float = 5000.0

    # ---- Plumbing ----------------------------------------------------------------------
    quotes_every_s: float = 20.0          # our best bid/ask for every leg (3 reads)
    reads_per_minute: int = 20            # the API key is shared with the other strategies
    writes_per_minute: int = 10
    details_cache: Path = ARB_ENGINE / "data" / "market_details.json"
    mm_state: Path = CUP / "market_maker" / "data" / "mm_state.json"
    db_path: Path = DATA / "nb.sqlite"
    state_path: Path = DATA / "nb_state.json"
    kill_file: Path = ROOT / "KILL"


def load_config(env_file: str | Path | None = None, tournament_slug: str | None = None) -> NBConfig:
    path = Path(env_file or os.environ.get("ARB_ENV_FILE") or CUP / ".env").expanduser()
    values = load_env_file(path)
    key = os.environ.get("SUPERMARKET_API_KEY") or values.get("SUPERMARKET_API_KEY")
    nvidia = os.environ.get("NVIDIA_API_KEY") or values.get("NVIDIA_API_KEY")
    if not key or not nvidia:
        raise SystemExit(f"SUPERMARKET_API_KEY and NVIDIA_API_KEY must be set in {path}")
    base = os.environ.get("SUPERMARKET_BASE_URL") or values.get("SUPERMARKET_BASE_URL") or DEFAULT_BASE_URL
    return NBConfig(api_key=key, nvidia_api_key=nvidia, base_url=base.rstrip("/"), tournament_slug=tournament_slug)
