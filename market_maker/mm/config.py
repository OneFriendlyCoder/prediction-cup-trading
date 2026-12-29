"""Market maker settings. Every parameter lives here; the env file holds only key + base URL."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from . import ARB_ENGINE, CUP, ROOT
from arb.config import DEFAULT_BASE_URL, load_env_file

DATA = ROOT / "data"


@dataclass(frozen=True)
class MMConfig:
    api_key: str
    base_url: str = DEFAULT_BASE_URL
    tournament_slug: str | None = None

    # ---- Market selection (re-run every select_every_s) --------------------------------
    max_markets: int = 8                  # legs quoted at once (max one leg per race)
    select_every_s: float = 300.0
    select_retry_s: float = 60.0          # retry sooner while nothing qualifies
    books_ready_fraction: float = 0.9     # first selection waits until 90% of books have arrived ...
    books_ready_timeout_s: float = 45.0   # ... or this long, whichever comes first
    stats_window_s: float = 3600.0        # rolling window for flow / spread stats
    warmup_s: float = 120.0               # live stats needed before selecting without recorder data
    min_market_spread_ticks: int = 3      # market spread needed to quote (0.015)
    min_pct_wide: float = 50.0            # % of time spread >= 3 ticks
    min_volume_per_h: float = 1000.0      # shares / hour
    min_notional_per_h: float = 200.0     # shares x price / hour
    max_jumps_per_h: float = 20.0         # mid moves >= 3 ticks
    price_low: float = 0.05
    price_high: float = 0.95

    # ---- Quoting ----------------------------------------------------------------------
    quote_model: str = "fn"               # "fn" = Feil-Nendel optimal (default); "linear" = fair-value; "as" = Avellaneda-Stoikov
    tick: float = 0.005
    min_width_ticks: int = 2              # our bid-ask width floor (0.010)
    vol_k: float = 1.0                    # min width also >= vol_k x recent mid volatility (ticks)
    vol_window_s: float = 300.0
    max_width_ticks: int = 8              # cap on the volatility-based width floor
    # 2-party races: fair(D) must lie within the other party's implied range
    # [1 - ask(R), 1 - bid(R)], widened by this many ticks; otherwise the race is skipped.
    max_complement_gap_ticks: int = 2
    liquidity_fraction: float = 0.10      # quote size = 10% of typical best-level size ...
    min_quote_size: int = 5               # ... clamped to [5, 20] shares
    max_quote_size: int = 20
    skew_unit_shares: int = 20            # shift both quotes 1 tick per 20 shares of inventory
    exit_priority_shares: int = 10        # with >= 10 shares held, the reducing side sits at the touch
    entry_improve_ticks: int = 0          # ENTRY side (adds inventory) joins the best price; improving it
                                          # attracted informed flow (5 of 6 entries lost within 60 s)
    exit_improve_ticks: int = 1           # EXIT side (reduces inventory) improves the best price by 1 tick
    min_hold_s: float = 120.0             # a younger position is not exited below its entry price
    max_inventory: int = 200              # shares per leg (YES-equivalent, either direction)
    quote_expiry_s: float = 120.0         # every quote auto-expires (dead-man switch), counted from
                                          # when it is sent: placing a batch can take ~30 s here
    requote_before_expiry_s: float = 20.0 # replace a quote this long before it expires
    min_refresh_s: float = 10.0           # gap between quote updates, counted from when the last one FINISHED
    min_rest_s: float = 30.0              # a safe quote stays up at least this long before being replaced
    requote_ticks: int = 2                # ... and only if its price is off by >= 2 ticks (or size by > 25%)
    size_change_to_requote: float = 0.25
    max_capital: float = 4000.0           # SUSQies committed across all resting quotes

    # ---- Size management: bigger quotes where the market is wide, deep and active ------
    max_quote_size_liquid: int = 100      # hard cap per quote in the best markets
    size_max_mult: float = 5.0            # up to 5x the base size ...
    size_depth_ref: float = 2000.0        # ... full depth credit at ~2,000 shares at the best price
    size_flow_ref: float = 20000.0        # ... full flow credit at ~20,000 shares/hour
    size_width_ref_ticks: int = 5         # ... full width credit at a 5-tick market spread
    size_risk_mult_cap: float = 3.0       # limits (inventory, skew, race loss) scale up to 3x
    size_min_fills: int = 5               # scale up a leg only after >= 5 of OUR fills there ...
                                          # ... whose average 60 s markout is >= 0 (earned, not assumed)

    # ---- Adverse selection: step a side back from the touch when it looks dangerous ----
    adverse_window_s: float = 1800.0      # our fills on a side in the last 30 min ...
    adverse_min_fills: int = 3            # ... at least 3, losing on average 60 s later -> back off
    adverse_max_back_ticks: int = 3
    imbalance_threshold: float = 0.6      # top-of-book (bidQ - askQ)/(bidQ + askQ) beyond +-0.6
    flow_window_s: float = 30.0           # trades in the last 30 s ...
    flow_min_shares: float = 100.0        # ... at least 100 shares ...
    flow_threshold: float = 0.6           # ... and 80/20 one-sided -> back off the side being hit
    fill_cooldown_s: float = 30.0         # just filled on a side -> one tick back for 30 s

    # ---- Selection discipline -------------------------------------------------------
    max_inventory_legs: int = 6           # while this many legs hold >= dust_shares, add no new markets
    dust_shares: int = 10                 # positions smaller than this are "dust" ...
    dust_max_cost_ticks: int = 2          # ... and get closed at market if that costs <= 2 ticks vs fair
    dust_every_s: float = 60.0
    min_selected_s: float = 1800.0        # keep a selected market at least 30 min if it still qualifies

    # ---- Feil & Nendel optimal market making (quote_model = "fn", mm/optimal.py) -------
    fn_gamma: float = 4e-3                # running inventory penalty (paper's value)
    fn_gamma_T: float = 1e-3              # settlement inventory penalty (paper's value)
    fn_delta: int = 10                    # shares per quote / per fill
    fn_Q: int = 100                       # inventory limit per market (shares, long or short)
    fn_nu: float = 1.0                    # boundary decay of fill intensities
    fn_recalib_s: float = 3600.0          # re-fit sigma, A, k and re-solve each market hourly
    fn_candle_days: float = 5.0           # hourly candles for sigma
    fn_trade_hours: float = 24.0          # trade tape for A and k
    fn_grid_p: int = 100                  # solver grid (100 x 30 gives the same quotes as 200 x 60)
    fn_grid_t: int = 30

    # ---- Avellaneda-Stoikov (quote_model = "as") -------------------------------------
    as_gamma: float = 12.0                # risk aversion per LOT; ~1 tick of reservation shift per lot
    as_lot_shares: int = 20               # inventory unit q (shares per lot)
    as_horizon_s: float = 1800.0          # rolling horizon tau (settlement is a month away)
    as_sigma_window_s: float = 900.0      # mid variance estimated over the last 15 min ...
    as_sigma_step_s: float = 10.0         # ... from mid changes sampled every 10 s
    as_sigma2_floor: float = 5e-8         # per-second variance floor (quiet books still get a spread)
    as_k_window_s: float = 3600.0         # trade-distance window for k
    as_k_default: float = 150.0           # used until a leg has >= 10 trades (mean distance ~0.007)
    as_k_min: float = 40.0
    as_k_max: float = 600.0
    as_max_cross_ticks: int = 1           # the inventory-REDUCING side may cross the book by 1 tick
    as_exit_at_touch_lots: float = 0.5    # with >= half a lot held, the reducing side is never behind the touch
    as_toxic_extra_ticks: int = 2         # widen each side by this much in toxic (join-mode) legs

    # ---- Risk -------------------------------------------------------------------------
    max_race_loss: float = 30.0           # worst-outcome loss per race (SUSQies)
    loss_stop: float = 100.0              # total MM P&L <= -100 -> cancel all, stop
    fast_move_ticks: int = 3              # mid moves >= 3 ticks ...
    fast_move_window_s: float = 10.0      # ... within 10 s -> pull that leg
    pull_cooldown_s: float = 60.0
    reduce_only_fraction: float = 0.75    # |inventory| > 75% of max ...
    reduce_only_after_s: float = 300.0    # ... for 5 min -> quote only the reducing side
    force_cut_after_s: float = 600.0      # at max (or race loss cap) for 10 min -> cross to halve
    markout_horizons: tuple[float, ...] = (30.0, 60.0)
    toxic_window_s: float = 600.0         # >= 3 losing fills (60 s markout < 0) in 10 min ...
    toxic_fills_to_join: int = 3
    join_mode_s: float = 1800.0           # ... -> join instead of improve for 30 min
    min_fills_to_judge: int = 30          # avg 60 s markout < 0 after 30 fills -> drop the leg

    # ---- Infrastructure ---------------------------------------------------------------
    reads_per_minute: int = 40            # key shared with recorder / arb (API: 100 reads/min)
    writes_per_minute: int = 20           # API: 30 writes/min
    order_timeout_s: float = 45.0         # long enough that slow order calls rarely time out ...
    in_flight_wait_s: float = 5.0         # ... and a "still in flight" retry waits 5 s, not 90 s
    guard_every_s: float = 0.5            # KILL / loss stop / fast-move checks, independent of quoting
    rebuild_every_s: float = 60.0         # rebuild inventory + cash from the exchange's fill history
    pending_fill_ttl_s: float = 600.0     # unknown-order fills wait this long for their order id
    # First live market-making session (UTC). Fills before the orders table recorded ids are
    # attributed by leg + time from here on (the arb engine was stopped while the MM ran live).
    mm_epoch: str = "2026-10-01T23:00:00Z"
    # Fills from orders we have no id for (orphans from abandoned batches) count as ours only if we
    # placed a live order on that leg within this many seconds before the fill. Orders found in the
    # arb engine's or value bettor's ledgers never count (they trade the same legs).
    orphan_window_s: float = 600.0
    foreign_ledgers: tuple = (ARB_ENGINE / "data" / "arb.sqlite", CUP / "value_bet" / "data" / "vb.sqlite")
    cash_probe_delay_s: float = 3.0       # balance re-read after the first quotes are confirmed
    channels_per_socket: int = 100
    resync_depth: int = 50
    history_points: int = 180             # dashboard price history per leg (10 s apart = 30 min)
    history_every_s: float = 10.0

    db_path: Path = DATA / "mm.sqlite"
    state_path: Path = DATA / "mm_state.json"
    log_path: Path = DATA / "mm.log"
    kill_file: Path = ROOT / "KILL"
    recorder_db: Path = DATA / "market.sqlite"   # optional recorded books/trades to seed stats (skipped if absent)
    details_cache: Path = ARB_ENGINE / "data" / "market_details.json"

    def ticks(self, price: float) -> int:
        return int(round(price / self.tick))

    def price(self, ticks: int) -> float:
        return round(ticks * self.tick, 3)


def load_config(env_file: str | Path | None = None, tournament_slug: str | None = None) -> MMConfig:
    path = Path(env_file or os.environ.get("ARB_ENV_FILE") or CUP / ".env").expanduser()
    values = load_env_file(path)
    key = os.environ.get("SUPERMARKET_API_KEY") or values.get("SUPERMARKET_API_KEY")
    if not key or key.lower().startswith("replace"):
        raise SystemExit(f"SUPERMARKET_API_KEY is not set. Add it to {path}")
    base = os.environ.get("SUPERMARKET_BASE_URL") or values.get("SUPERMARKET_BASE_URL") or DEFAULT_BASE_URL
    return MMConfig(api_key=key, base_url=base.rstrip("/"), tournament_slug=tournament_slug)
