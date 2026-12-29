"""Configuration.

Secrets and endpoint come from an env file OUTSIDE the engine folder:
    <predictions-cup>/.env   ->  SUPERMARKET_API_KEY, SUPERMARKET_BASE_URL
(override the file location with --env-file or ARB_ENV_FILE; real env vars win over the file).

Every trading parameter lives here, in the `Config` defaults below. Edit them in code.
Live trading is switched on only by the CLI flag `run --live`.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

PACKAGE_DIR = Path(__file__).resolve().parent
ENGINE_DIR = PACKAGE_DIR.parent
DEFAULT_ENV_FILE = ENGINE_DIR.parent / ".env"
DEFAULT_BASE_URL = "https://sig.thesuper.market/api/v1"


def load_env_file(path: Path) -> dict[str, str]:
    """Parse simple KEY=VALUE lines. Supports comments, blank lines, `export`, quotes."""
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, sep, value = line.partition("=")
        if not sep:
            continue
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        elif " #" in value or "\t#" in value:
            # Inline comment on an unquoted value: `KEY=1   # note`
            value = value.replace("\t#", " #").split(" #", 1)[0].rstrip()
        values[key] = value
    return values


@dataclass(frozen=True)
class Config:
    api_key: str
    base_url: str = DEFAULT_BASE_URL
    tournament_slug: str | None = None   # None = auto-detect (or pass --tournament SLUG)

    # ---- Opportunity thresholds -------------------------------------------------------
    min_edge: float = 0.01          # min edge per set on the WORST set taken (2 ticks)
    min_profit: float = 0.0         # min total expected profit per arb, in SUSQies
    depth_fraction: float = 0.7     # plan to take at most this share of each visible level

    # ---- Position sizing (conservative values for the first live test) ----------------
    max_sets: int = 10              # max sets per arb; 0 = no cap (cash caps still apply)
    max_fraction: float = 0.02      # max share of cash spent on one arb
    cash_buffer: float = 0.20       # never spend this share of cash

    # ---- Repair: max loss accepted to fix an unbalanced fill (the smaller of the two) ---
    repair_loss_cap: float = 0.005         # share of cash
    repair_loss_cap_trade: float = 0.02    # share of the trade's own entry cost

    # ---- Groups (one race, one binary market per party) --------------------------------
    max_legs: int = 10              # multi-leg endpoint limit
    min_minutes_to_settlement: float = 30.0
    # Group ids (e.g. "race:62978:98108", "title:u.s. senate") where you verified one listed
    # party MUST win. Only these may trade all_yes. Run `python3 -m arb groups` to see ids.
    exhaustive_groups: frozenset[str] = frozenset()
    exclude_groups: frozenset[str] = frozenset()
    exclude_markets: frozenset[str] = frozenset()

    # ---- Loop and API budgets (API limits: 100 reads / 30 writes per minute) ----------
    book_depth: int = 20
    poll_seconds: float = 10.0
    group_refresh_seconds: float = 1800.0
    cooldown_seconds: float = 30.0
    reads_per_minute: int = 90
    writes_per_minute: int = 25
    timeout_seconds: float = 15.0

    # ---- Auto-unwind: sell sets when selling now beats holding them to settlement -------
    # A set pays (legs - 1) at settlement. Each set sold must fetch at least payout + premium
    # (walking every leg's depth), at most depth_fraction of what clears that price is sent,
    # and the total gain over holding must be at least unwind_min_gain.
    unwind_enabled: bool = True
    unwind_min_premium: float = 0.01        # per set above the payout: 2 ticks of cushion against slippage
    unwind_min_gain: float = 0.50           # SUSQies over holding, per unwind
    unwind_every_seconds: float = 60.0
    unwind_max_per_cycle: int = 3           # races unwound per check
    vb_db: Path = ENGINE_DIR.parent / "value_bet" / "data" / "vb.sqlite"       # value-bet shares are not ours
    mm_state: Path = ENGINE_DIR.parent / "market_maker" / "data" / "mm_state.json"

    db_path: Path = ENGINE_DIR / "data" / "arb.sqlite"
    details_cache: Path = ENGINE_DIR / "data" / "market_details.json"
    kill_file: Path = ENGINE_DIR / "KILL"
    unwound_file: Path = ENGINE_DIR / "data" / "unwound_groups.json"   # races unwound from the dashboard: never re-buy
    env_file: Path = DEFAULT_ENV_FILE

    @property
    def max_sets_or_none(self) -> int | None:
        return self.max_sets if self.max_sets > 0 else None


def load_config(env_file: str | Path | None = None, tournament_slug: str | None = None) -> Config:
    path = Path(env_file or os.environ.get("ARB_ENV_FILE") or DEFAULT_ENV_FILE).expanduser()
    file_values = load_env_file(path)

    def get(name: str) -> str | None:
        value = os.environ.get(name) or file_values.get(name)
        return value or None

    api_key = get("SUPERMARKET_API_KEY")
    if not api_key or api_key.lower().startswith("replace"):
        raise SystemExit(f"SUPERMARKET_API_KEY is not set. Add it to {path}")

    cfg = Config(
        api_key=api_key,
        base_url=(get("SUPERMARKET_BASE_URL") or DEFAULT_BASE_URL).rstrip("/"),
        tournament_slug=tournament_slug,
        env_file=path,
    )
    validate(cfg)
    return cfg


def validate(cfg: Config) -> None:
    checks = [
        (0 < cfg.min_edge < 1, "min_edge must be in (0, 1)"),
        (0 < cfg.depth_fraction <= 1, "depth_fraction must be in (0, 1]"),
        (0 < cfg.max_fraction <= 1, "max_fraction must be in (0, 1]"),
        (0 <= cfg.cash_buffer < 1, "cash_buffer must be in [0, 1)"),
        (cfg.max_sets >= 0, "max_sets must be >= 0"),
        (2 <= cfg.max_legs <= 10, "max_legs must be between 2 and 10"),
        (1 <= cfg.book_depth <= 200, "book_depth must be between 1 and 200"),
        (0 < cfg.reads_per_minute <= 100, "reads_per_minute must be in (0, 100]"),
        (0 < cfg.writes_per_minute <= 30, "writes_per_minute must be in (0, 30]"),
    ]
    for ok, message in checks:
        if not ok:
            raise SystemExit(f"invalid config: {message}")
