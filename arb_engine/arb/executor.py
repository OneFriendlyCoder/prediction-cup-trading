"""Order placement for arbs: send all legs atomically, clean up, verify fills, repair."""
from __future__ import annotations

import logging
import time
import uuid
from dataclasses import dataclass, replace
from typing import Callable

from .client import ApiError
from .config import Config
from .ledger import Ledger
from .models import GroupBook, LegPlan, Opportunity, payout_per_set
from .repair import LegFill, apply_repair_fills, plan_repair, spent

log = logging.getLogger(__name__)

# Client errors that mean "the order was not placed" (no exposure, nothing to reconcile).
REJECTED_STATUS = {400, 401, 403, 404, 409, 422}


@dataclass(frozen=True)
class ExecutionOutcome:
    status: str          # filled | repaired | nothing_filled | rejected | unbalanced | unknown
    sets: int
    expected_pnl: float | None
    detail: str

    @property
    def needs_attention(self) -> bool:
        return self.status in {"unbalanced", "unknown"}


def side_price_from_fill(side: str, avg_fill_price: float | None, limit_price: float) -> float:
    """Side-relative average price from GET /orders/{id}/fills.

    The docs say fill prices are YES-denominated. For a NO leg that means cost = 1 - price.
    To guard against the field already being side-relative, we pick whichever reading is
    closer to the leg's limit price. Falls back to the limit price when there is no average.
    """
    if avg_fill_price is None:
        return limit_price
    price = float(avg_fill_price)
    if side == "yes":
        return price
    complement = 1.0 - price
    return complement if abs(complement - limit_price) <= abs(price - limit_price) else price


class Executor:
    def __init__(
        self,
        client,
        cfg: Config,
        tournament_id: str,
        ledger: Ledger,
        book_fetcher: Callable[[str], GroupBook],
        cash_getter: Callable[[], float] | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.client = client
        self.cfg = cfg
        self.tournament_id = tournament_id
        self.ledger = ledger
        self.book_fetcher = book_fetcher
        self.cash_getter = cash_getter
        self.sleep = sleep

    # --- API steps -------------------------------------------------------------------------

    def submit(self, legs: tuple[LegPlan, ...]) -> tuple[str, dict, list[dict]]:
        """One atomic multi-leg request. The idempotency key is reused on client retries."""
        key = f"arb-{uuid.uuid4()}"
        body = {
            "idempotencyKey": key,
            "legs": [
                {
                    "exchangeId": leg.exchange_id,
                    "side": leg.side,
                    "action": leg.action,
                    "quantity": leg.qty,
                    "price": leg.price,
                    "tournamentId": self.tournament_id,
                }
                for leg in legs
            ],
        }
        response = self.client.post("/orders/multi-leg", body)
        results = sorted(response.get("results") or [], key=lambda r: r.get("index", 0))
        data = [result.get("data") or {} for result in results]
        if len(data) != len(legs):
            raise ApiError(0, "BAD_RESPONSE", f"expected {len(legs)} leg results, got {len(data)}")
        return key, body, data

    def cancel_exchange(self, exchange_id: str) -> bool:
        """Cancel all our open orders on one exchange. True once the API confirms with 200."""
        for attempt in range(5):
            try:
                self.client.post(
                    "/orders/cancel-all",
                    {"exchangeId": exchange_id, "tournamentId": self.tournament_id},
                )
                return True
            except ApiError as exc:
                if exc.status != 503:
                    log.error("cancel-all for exchange %s failed: %s", exchange_id, exc)
                    return False
                self.sleep(min(8.0, 2.0 ** attempt))
        return False

    def collect_fills(self, legs: tuple[LegPlan, ...], results: list[dict]) -> list[LegFill]:
        fills = []
        for leg, data in zip(legs, results):
            order_id = data.get("orderId")
            if data.get("open"):
                # The leg was resting (now cancelled): read its final fills.
                report = self.client.get(f"/orders/{order_id}/fills", {"limit": 1})
                filled = int(round(abs(float(report.get("totalQuantityFilled") or 0))))
                avg = side_price_from_fill(leg.side, report.get("avgFillPrice"), leg.price)
            else:
                filled = int(round(abs(float(data.get("quantityTraded") or 0))))
                total = data.get("totalCost")
                avg = abs(float(total)) / filled if filled and total is not None else leg.price
            fills.append(
                LegFill(leg.exchange_id, leg.side, str(order_id) if order_id else None, filled, avg)
            )
        return fills

    # --- Flow --------------------------------------------------------------------------------

    def _place_and_settle(
        self, opportunity_id: int, phase: str, legs: tuple[LegPlan, ...]
    ) -> tuple[list[LegFill] | None, ExecutionOutcome | None]:
        """Send legs, cancel leftovers, read fills. Returns (fills, None) or (None, outcome)."""
        try:
            key, body, results = self.submit(legs)
        except ApiError as exc:
            status = "rejected" if exc.status in REJECTED_STATUS else "unknown"
            self.ledger.record_execution(opportunity_id, phase, None, None, None, status, str(exc))
            return None, ExecutionOutcome(status, 0, None, f"{phase} submit failed: {exc}")

        execution_id = self.ledger.record_execution(
            opportunity_id, phase, key, body, results, "submitted"
        )
        resting = [leg.exchange_id for leg, data in zip(legs, results) if data.get("open")]
        for exchange_id in resting:
            if not self.cancel_exchange(exchange_id):
                return None, ExecutionOutcome(
                    "unknown", 0, None, f"{phase}: could not confirm cancel on exchange {exchange_id}"
                )
        try:
            fills = self.collect_fills(legs, results)
        except ApiError as exc:
            return None, ExecutionOutcome("unknown", 0, None, f"{phase}: fill lookup failed: {exc}")
        self.ledger.record_fills(execution_id, fills)
        return fills, None

    def execute(self, opportunity_id: int, opp: Opportunity) -> ExecutionOutcome:
        outcome = self._execute(opportunity_id, opp)
        self.ledger.record_outcome(
            opportunity_id, outcome.status, outcome.sets, outcome.expected_pnl, outcome.detail
        )
        log_fn = log.error if outcome.needs_attention else log.info
        log_fn("group %s %s: %s", opp.group_id, outcome.status, outcome.detail)
        return outcome

    def _enter(
        self, opportunity_id: int, opp: Opportunity
    ) -> tuple[list[LegFill] | None, ExecutionOutcome | None]:
        """Leg in: the riskiest leg alone first, then the rest sized to what it filled.

        Live fills showed the leg that fails is the cheapest one (its price depends on the
        favourite's high YES bid, which gets pulled or taken first). Sending it alone means a
        miss costs nothing: it is cancelled and nothing else is bought.
        """
        first = min(opp.legs, key=lambda leg: leg.price)
        rest = tuple(leg for leg in opp.legs if leg is not first)

        first_fills, failure = self._place_and_settle(opportunity_id, "entry_first", (first,))
        if failure:
            return None, failure
        assert first_fills is not None
        got = first_fills[0].filled
        if got == 0:
            return None, ExecutionOutcome("nothing_filled", 0, 0.0, "first leg did not fill; no exposure")

        rest = tuple(replace(leg, qty=got) for leg in rest)
        rest_fills, failure = self._place_and_settle(opportunity_id, "entry_rest", rest)
        if failure:
            # The first leg is filled but the rest is unconfirmed: needs a human.
            return None, ExecutionOutcome(
                "unknown", 0, None, f"first leg filled {got}; rest failed: {failure.detail}"
            )
        assert rest_fills is not None
        by_exchange = {fill.exchange_id: fill for fill in first_fills + rest_fills}
        return [by_exchange[leg.exchange_id] for leg in opp.legs], None

    def _execute(self, opportunity_id: int, opp: Opportunity) -> ExecutionOutcome:
        fills, failure = self._enter(opportunity_id, opp)
        if failure:
            return failure
        assert fills is not None

        payout = payout_per_set(opp.kind, len(fills))
        sets = min(fill.filled for fill in fills)
        if max(fill.filled for fill in fills) == 0:
            return ExecutionOutcome("nothing_filled", 0, 0.0, "no leg filled")
        if sets == max(fill.filled for fill in fills):
            pnl = sets * payout - spent(fills)
            return ExecutionOutcome("filled", sets, round(pnl, 6), f"{sets} sets, expected +{pnl:.2f}")

        loss_cap = min(
            self.cfg.repair_loss_cap * self._cash_hint(fills),
            self.cfg.repair_loss_cap_trade * opp.total_cost,
        )
        book = self.book_fetcher(opp.group_id)
        plan = plan_repair(fills, opp.kind, book, loss_cap)
        log.warning("group %s unbalanced fills %s -> %s", opp.group_id,
                    [f.filled for f in fills], plan.reason)
        if plan.action == "hold":
            return ExecutionOutcome("unbalanced", sets, plan.expected_pnl, f"holding: {plan.reason}")

        repair_fills, failure = self._place_and_settle(
            opportunity_id, f"repair_{plan.action}", plan.orders
        )
        if failure:
            return ExecutionOutcome(failure.status if failure.status == "unknown" else "unbalanced",
                                    sets, None, failure.detail)
        assert repair_fills is not None

        actions = {order.exchange_id: order.action for order in plan.orders}
        merged = apply_repair_fills(fills, repair_fills, actions)
        low = min(fill.filled for fill in merged)
        high = max(fill.filled for fill in merged)
        if low != high:
            return ExecutionOutcome(
                "unbalanced", low, None, f"repair {plan.action} left legs at {[f.filled for f in merged]}"
            )
        proceeds = sum(
            f.filled * f.avg_price for f in repair_fills if actions.get(f.exchange_id) == "sell"
        )
        bought = spent(fills) + sum(
            f.filled * f.avg_price for f in repair_fills if actions.get(f.exchange_id) == "buy"
        )
        pnl = low * payout - bought + proceeds
        return ExecutionOutcome("repaired", low, round(pnl, 6), f"{plan.action}: {low} sets, expected {pnl:+.2f}")

    def _cash_hint(self, fills: list[LegFill]) -> float:
        """Cash basis for the repair loss cap. Falls back to cost / max_fraction."""
        if self.cash_getter is not None:
            try:
                return float(self.cash_getter())
            except ApiError:
                pass
        return spent(fills) / max(self.cfg.max_fraction, 1e-9)
