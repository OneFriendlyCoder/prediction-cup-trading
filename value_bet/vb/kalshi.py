"""Read-only Kalshi market data (public endpoints, no API key)."""
from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Iterator

log = logging.getLogger(__name__)


class KalshiError(Exception):
    pass


class Kalshi:
    def __init__(self, base: str, timeout: float = 30.0, min_interval: float = 0.15, attempts: int = 4):
        self.base = base.rstrip("/")
        self.timeout = timeout
        self.min_interval = min_interval      # stay far below the public rate limit
        self.attempts = attempts
        self._last = 0.0

    def get(self, path: str, params: dict | None = None) -> dict:
        url = f"{self.base}{path}" + (f"?{urllib.parse.urlencode(params)}" if params else "")
        for attempt in range(self.attempts):
            wait = self.min_interval - (time.monotonic() - self._last)
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()
            try:
                req = urllib.request.Request(url, headers={"Accept": "application/json",
                                                           "User-Agent": "predictions-cup-value-bet"})
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    return json.load(resp)
            except urllib.error.HTTPError as exc:
                if exc.code not in (429, 500, 502, 503, 504) or attempt == self.attempts - 1:
                    raise KalshiError(f"GET {path}: HTTP {exc.code}") from exc
            except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
                if attempt == self.attempts - 1:
                    raise KalshiError(f"GET {path}: {exc}") from exc
            time.sleep(1.5 * 2 ** attempt)
        raise KalshiError(f"GET {path}: gave up")

    def open_events(self) -> Iterator[dict]:
        """Every open election/politics event, with its markets."""
        cursor = None
        while True:
            params = {"status": "open", "limit": 200, "with_nested_markets": "true"}
            if cursor:
                params["cursor"] = cursor
            page = self.get("/events", params)
            for event in page.get("events") or []:
                if event.get("category") in ("Elections", "Politics"):
                    yield event
            cursor = page.get("cursor")
            if not cursor:
                return

    def markets(self, tickers: list[str]) -> dict[str, dict]:
        out: dict[str, dict] = {}
        for start in range(0, len(tickers), 100):
            chunk = tickers[start:start + 100]
            page = self.get("/markets", {"tickers": ",".join(chunk), "limit": 200})
            for market in page.get("markets") or []:
                out[market["ticker"]] = market
        return out


def num(value) -> float | None:
    try:
        return None if value in (None, "") else float(value)
    except (TypeError, ValueError):
        return None


def quote(market: dict) -> tuple[float | None, float | None, float]:
    """(yes bid, yes ask, lifetime volume) of a Kalshi market."""
    bid, ask = num(market.get("yes_bid_dollars")), num(market.get("yes_ask_dollars"))
    volume = num(market.get("volume_fp")) or num(market.get("volume")) or 0.0
    if bid is not None and bid <= 0:
        bid = None
    if ask is not None and ask >= 1:
        ask = None
    return bid, ask, volume
