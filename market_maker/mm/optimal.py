"""Optimal market making in prediction markets (Feil & Nendel 2026, arXiv:2607.17991).

Model (time normalised so that t=1 is settlement, see calibrate()):
  price      p = f(L), f = logistic, L = log-odds; dp = p(1-p) sigma dW   (martingale)
  fills      Lambda_b(p, pi) = A sqrt(p(1-p)) (2pi/(pi+p))^nu          exp(-k (p - pi))
             Lambda_a(p, pi) = A sqrt(p(1-p)) (2(1-pi)/(2-pi-p))^nu    exp(-k (pi - p))
             each fill is Delta shares; inventory q in {-Q, ..., Q}
  objective  max E[ X_T + q_T Y - gamma_T q_T^2 p_T(1-p_T) - gamma int q^2 p^2(1-p)^2 sigma^2 dt ]
Reduced HJB for V(t, p, q) (value = x + q p + V):
  0 = -V_t - 1/2 s^2 V_pp + gamma q^2 s^2 - H_b(p; (V(q) - V(q+D))/D) - H_a(p; (V(q) - V(q-D))/D)
  H(p; z) = D max_pi Lambda(p, pi) (G(p, pi) - z),  G_b = p - pi,  G_a = pi - p,   V(1, p, q) = -gamma_T q^2 p(1-p)
Solved backward with implicit Euler in p and a fixed-point iteration for the H terms (section 4.2).
Optimal quotes: argmax of Lambda (G - z) at the current (t, p, q), over the exchange's 0.005 tick grid.

Departures from the paper (documented): sigma is a constant fitted per market (the paper's time and
uncertainty terms sigma_1, sigma_2 are set to 0) and the activity A has no time acceleration (A_1 = 0);
we do not have the data to fit those terms. Both are easy to add to `Params`.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

TICK = 0.005
PI = np.round(np.arange(1, 200) * TICK, 3)          # candidate quotes 0.005 .. 0.995


@dataclass(frozen=True)
class Params:
    sigma: float          # log-odds volatility per sqrt(model time); model time 1 = settlement
    A: float              # executions per model time for a quote AT the mid, at p = 1/2 scale
    k: float              # spread sensitivity (per unit of price)
    nu: float = 1.0
    gamma: float = 4e-3
    gamma_T: float = 1e-3
    Q: int = 100
    delta: int = 10


@dataclass
class Solution:
    params: Params
    t: np.ndarray         # (Nt+1,)
    p: np.ndarray         # (Np+1,)
    q: np.ndarray         # (nq,)
    V: np.ndarray         # (Nt+1, Np+1, nq)


def intensities(p: np.ndarray, prm: Params) -> tuple[np.ndarray, np.ndarray]:
    """Lambda_b, Lambda_a on the (p-grid x quote-grid)."""
    P, X = p[:, None], PI[None, :]
    act = prm.A * np.sqrt(P * (1 - P))
    lb = act * (2 * X / (X + P)) ** prm.nu * np.exp(-prm.k * (P - X))
    la = act * (2 * (1 - X) / (2 - X - P)) ** prm.nu * np.exp(-prm.k * (X - P))
    return lb, la


def solve(prm: Params, n_p: int = 200, n_t: int = 60, tol: float = 1e-9, max_iter: int = 200) -> Solution:
    """Backward implicit Euler (section 4.2). The fill terms are handled by policy iteration with the
    own-inventory term implicit: for the current optimal quotes pi*, H = D Lambda* (G* - z) is linear in
    V, so each step solves, per inventory level q, a tridiagonal system
        (I - h/2 s2 D2 + h (Lb* + La*)) V(q) = V_{n+1}(q) - h gamma q^2 s2 + h [D Lb* Gb* + Lb* V(q+D) + ...]
    with V(q +/- D) from the previous iterate. Diagonally dominant, so it converges at any fill rate
    (the paper's plain fixed point needs h * fill rate < 1)."""
    from scipy.linalg import solve_banded
    p = np.linspace(1e-3, 1 - 1e-3, n_p + 1)
    t = np.linspace(0.0, 1.0, n_t + 1)
    q = np.arange(-prm.Q, prm.Q + 1, prm.delta, dtype=float)
    nq, D = len(q), float(prm.delta)
    s2 = (p * (1 - p) * prm.sigma) ** 2
    lb, la = intensities(p, prm)
    Gb, Ga = p[:, None] - PI[None, :], PI[None, :] - p[:, None]
    dp, h = p[1] - p[0], t[1] - t[0]
    c = 0.5 * h * s2 / dp ** 2                                   # diffusion weight per node
    lower, upper = -c.copy(), -c.copy()                          # Neumann: ghost node mirrors the neighbour
    upper[0] *= 2.0
    lower[-1] *= 2.0
    run = prm.gamma * (q[None, :] ** 2) * s2[:, None]
    rows = np.arange(n_p + 1)

    def policy(Vn):
        """Optimal quote index and its intensity/gain per (p, q), given V at this step."""
        zb = np.zeros_like(Vn); za = np.zeros_like(Vn)
        zb[:, :-1] = (Vn[:, :-1] - Vn[:, 1:]) / D
        za[:, 1:] = (Vn[:, 1:] - Vn[:, :-1]) / D
        ib = np.argmax(lb[:, None, :] * (Gb[:, None, :] - zb[:, :, None]), axis=2)
        ia = np.argmax(la[:, None, :] * (Ga[:, None, :] - za[:, :, None]), axis=2)
        Lb, La = lb[rows[:, None], ib], la[rows[:, None], ia]
        Lb[:, -1] = 0.0                                          # q = Q: no bid
        La[:, 0] = 0.0                                           # q = -Q: no ask
        return Lb, La, Gb[rows[:, None], ib], Ga[rows[:, None], ia]

    V = np.empty((n_t + 1, n_p + 1, nq))
    V[-1] = -prm.gamma_T * (q[None, :] ** 2) * (p * (1 - p))[:, None]
    for n in range(n_t - 1, -1, -1):
        Vk = V[n + 1].copy()
        for _ in range(max_iter):
            Lb, La, gb, ga = policy(Vk)
            up = np.zeros_like(Vk); dn = np.zeros_like(Vk)
            up[:, :-1] = Vk[:, 1:]; dn[:, 1:] = Vk[:, :-1]
            rhs = V[n + 1] - h * run + h * (D * Lb * gb + Lb * up + D * La * ga + La * dn)
            Vnew = np.empty_like(Vk)
            for j in range(nq):
                ab = np.zeros((3, n_p + 1))
                ab[0, 1:] = upper[:-1]
                ab[1] = 1 + 2 * c + h * (Lb[:, j] + La[:, j])
                ab[2, :-1] = lower[1:]
                Vnew[:, j] = solve_banded((1, 1), ab, rhs[:, j])
            done = np.max(np.abs(Vnew - Vk)) < tol
            Vk = Vnew
            if done:
                break
        V[n] = Vk
    return Solution(prm, t, p, q, V)


def _value(sol: Solution, t: float, p: float, q: float) -> float:
    """V at an arbitrary (t, p, q): linear interpolation in each of the three coordinates."""
    t = min(max(t, 0.0), 1.0)
    p = min(max(p, sol.p[0]), sol.p[-1])
    q = min(max(q, sol.q[0]), sol.q[-1])
    out = 0.0
    it, ip, iq = (min(np.searchsorted(a, x, side="right") - 1, len(a) - 2) for a, x in ((sol.t, t), (sol.p, p), (sol.q, q)))
    wt = (t - sol.t[it]) / (sol.t[it + 1] - sol.t[it])
    wp = (p - sol.p[ip]) / (sol.p[ip + 1] - sol.p[ip])
    wq = (q - sol.q[iq]) / (sol.q[iq + 1] - sol.q[iq])
    for a, ca in ((it, 1 - wt), (it + 1, wt)):
        for b, cb in ((ip, 1 - wp), (ip + 1, wp)):
            for c, cc in ((iq, 1 - wq), (iq + 1, wq)):
                out += ca * cb * cc * sol.V[a, b, c]
    return out


def optimal_quotes(sol: Solution, t: float, p: float, q: float) -> tuple[float | None, float | None]:
    """Optimal (bid, ask) on the tick grid at state (t, p, q); None on a side the inventory limit closes."""
    prm, D = sol.params, float(sol.params.delta)
    lb, la = intensities(np.array([p]), prm)
    v = _value(sol, t, p, q)
    bid = ask = None
    # Off the Delta grid (partial fills), the last step to the limit is the remaining room.
    up, dn = min(D, prm.Q - q), min(D, prm.Q + q)
    if up > 1e-9:
        zb = (v - _value(sol, t, p, q + up)) / up
        bid = float(PI[np.argmax(lb[0] * ((p - PI) - zb))])
    if dn > 1e-9:
        za = (v - _value(sol, t, p, q - dn)) / dn
        ask = float(PI[np.argmax(la[0] * ((PI - p) - za))])
    return bid, ask


# ---- calibration from Super Market data ------------------------------------------------

def logit(p: float) -> float:
    p = min(max(p, 1e-3), 1 - 1e-3)
    return math.log(p / (1 - p))


def calibrate(hourly_closes: list[float], trades: list[tuple[float, float, float]], p_now: float,
              days_to_settlement: float, base: Params) -> Params:
    """hourly_closes: oldest first; trades: (ts, price, size) over the trade window.
    sigma: realised log-odds vol per sqrt(day), scaled to model time (x sqrt(days)).
    k: trades' distance from the prevailing price is ~ Exp(k): k = 1 / mean distance.
    A: executions per side per day at the mid, divided by sqrt(p(1-p)), times days (model time).
    ponytail: the prevailing price at a trade is the rolling median of nearby trades (no historical book);
    k and A are first-order estimates, clamped to sane ranges."""
    x = [logit(c) for c in hourly_closes if c is not None]
    d = [b - a for a, b in zip(x, x[1:])]
    sig_hour = math.sqrt(sum(v * v for v in d) / len(d)) if len(d) >= 5 else 0.05
    sigma_day = min(max(sig_hour * math.sqrt(24), 0.02), 1.0)
    days = max(days_to_settlement, 0.5)
    prices = [px for _, px, _ in trades]
    dist = []
    for i, px in enumerate(prices):
        window = sorted(prices[max(0, i - 10): i + 11])
        dist.append(abs(px - window[len(window) // 2]))
    mean_d = (sum(dist) / len(dist)) if dist else 0.01
    k = min(max(1.0 / max(mean_d, TICK / 2), 10.0), 300.0)
    span_days = (max(t for t, _, _ in trades) - min(t for t, _, _ in trades)) / 86400 if len(trades) >= 2 else 1.0
    per_side_day = (len(trades) / 2) / max(span_days, 1 / 24) if trades else 1.0
    a_day = per_side_day * math.e / max(math.sqrt(p_now * (1 - p_now)), 0.05)   # e: E[exp(k d)] at mean d = 1/k
    return Params(sigma=sigma_day * math.sqrt(days), A=max(a_day * days, 1.0), k=k, nu=base.nu,
                  gamma=base.gamma, gamma_T=base.gamma_T, Q=base.Q, delta=base.delta)


# ---- quoting a live book ---------------------------------------------------------------

def plan_quote_fn(bids, asks, inventory: int, model: dict, now: float, cfg, reduce_only: bool = False):
    """QuotePlan from the solved model. model: {"sol", "solved_at", "end_ts", "params"}.
    The optimal quotes are already on the tick grid; we only keep them from crossing the book,
    size them Delta, and withdraw the side the inventory limit closes."""
    from .quoting import QuotePlan, microprice
    plan = QuotePlan()
    fair = microprice(bids, asks)
    if fair is None:
        plan.reason = "one side of the book is empty"
        return plan
    sol, prm = model["sol"], model["params"]
    span = max(model["end_ts"] - model["solved_at"], 1.0)
    t = min(max((now - model["solved_at"]) / span, 0.0), 1.0)
    bb, ba = bids[0][0], asks[0][0]
    plan.fair, plan.best_bid, plan.best_ask = round(fair, 4), bb, ba
    bid, ask = optimal_quotes(sol, t, fair, inventory)
    if bid is not None:
        bid = min(bid, round(ba - TICK, 3))                     # never cross: at most one tick under the ask
    if ask is not None:
        ask = max(ask, round(bb + TICK, 3))
    bid_size = min(prm.delta, prm.Q - inventory) if bid is not None else 0
    ask_size = min(prm.delta, prm.Q + inventory) if ask is not None else 0
    if reduce_only:
        bid_size = bid_size if inventory < 0 else 0
        ask_size = ask_size if inventory > 0 else 0
    if bid_size > 0:
        plan.bid, plan.bid_size = bid, int(bid_size)
    if ask_size > 0:
        plan.ask, plan.ask_size = ask, int(ask_size)
    if plan.bid is not None and plan.ask is not None:
        plan.width_ticks = round((plan.ask - plan.bid) / TICK)
        plan.reservation = round((plan.ask + plan.bid) / 2, 4)            # quote midpoint; skew = this - fair
    plan.sigma2, plan.k = prm.sigma ** 2, prm.k
    plan.reason = (f"FN optimal: sigma {prm.sigma:.2f}, A {prm.A:.0f}, k {prm.k:.0f}, t {t:.2f}"
                   + (f", skew {plan.reservation - fair:+.4f}" if plan.reservation is not None else ""))
    return plan
