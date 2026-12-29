"""Feil & Nendel optimal quotes: the paper's qualitative results, plus our live-book rules."""
import math
import time
from types import SimpleNamespace

import mm  # noqa: F401  (sys.path for arb)
from mm.optimal import Params, calibrate, optimal_quotes, plan_quote_fn, solve

PRM = Params(sigma=0.6, A=100, k=35)            # the paper's Table 1 (constant parts)
SOL = solve(PRM, n_p=100, n_t=30, tol=1e-7)


def skew(p, q):
    b, a = optimal_quotes(SOL, 0.0, p, q)
    return (a + b) / 2 - p


def test_skew_falls_with_inventory_and_is_zero_flat_at_half():
    assert abs(skew(0.5, 0)) < 1e-9                                   # paper fig. 3
    assert skew(0.5, -50) > skew(0.5, -20) > 0 > skew(0.5, 20) > skew(0.5, 50)


def test_skew_sign_from_asymmetric_intensities():
    assert skew(0.2, 0) > 0 and skew(0.8, 0) < 0                      # paper fig. 2


def test_inventory_limit_withdraws_the_closed_side():
    assert optimal_quotes(SOL, 0.0, 0.5, 100)[0] is None and optimal_quotes(SOL, 0.0, 0.5, 100)[1] is not None
    assert optimal_quotes(SOL, 0.0, 0.5, -100)[1] is None


def test_plan_never_crosses_and_sizes_delta():
    model = {"sol": SOL, "params": PRM, "solved_at": 0.0, "end_ts": 10.0 ** 9}
    tight = plan_quote_fn([(0.495, 50)], [(0.50, 50)], 0, model, 1.0, SimpleNamespace())
    assert tight.bid < 0.50 and tight.ask > 0.495 and tight.bid_size == tight.ask_size == 10
    near_limit = plan_quote_fn([(0.45, 50)], [(0.55, 50)], 95, model, 1.0, SimpleNamespace())
    assert near_limit.bid_size == 5 and near_limit.ask_size == 10
    reduce = plan_quote_fn([(0.45, 50)], [(0.55, 50)], 40, model, 1.0, SimpleNamespace(), reduce_only=True)
    assert reduce.bid is None and reduce.ask is not None


def test_calibrate_scales_to_model_time():
    closes = [0.30 + 0.01 * math.sin(i) for i in range(120)]                     # hourly
    now = time.time()
    trades = [(now - 3600 * 24 + i * 600, 0.30 + (0.01 if i % 2 else -0.01), 10) for i in range(144)]
    prm = calibrate(closes, trades, 0.30, 25.0, Params(sigma=1, A=1, k=35))
    assert 0.02 * 5 <= prm.sigma <= 1.0 * 5                                      # per sqrt(day) x sqrt(25 days)
    assert 10 <= prm.k <= 300 and prm.A > 100                                    # ~72 per side/day x e x 25 days
    assert (prm.gamma, prm.gamma_T, prm.Q, prm.delta) == (4e-3, 1e-3, 100, 10)
