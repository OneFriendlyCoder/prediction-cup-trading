"""Minimal stdlib HTTP client for the Super Market API.

- Auth via `Authorization: Bearer <key>`.
- Separate sliding-window budgets for reads (GET) and writes (everything else).
- Retries: network errors, 429 (honours Retry-After), 5xx, and 409 REQUEST_IN_FLIGHT.
  Every write this engine sends is idempotent (orders carry an idempotencyKey, and
  cancel-all is idempotent by nature), so retrying writes is safe.
"""
from __future__ import annotations

import json
import logging
import random
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from typing import Any, Callable

log = logging.getLogger(__name__)

RETRYABLE_STATUS = {429, 500, 502, 503, 504}
IN_FLIGHT_WAIT_SECONDS = 90.0


class ApiError(Exception):
    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        details: Any = None,
        retry_after: float | None = None,
    ):
        super().__init__(f"{status} {code}: {message}")
        self.status = status
        self.code = code
        self.message = message
        self.details = details
        self.retry_after = retry_after

    @classmethod
    def from_response(cls, status: int, payload: Any, headers: dict[str, str]) -> "ApiError":
        error = payload.get("error") if isinstance(payload, dict) else None
        error = error if isinstance(error, dict) else {}
        retry_after = None
        raw_retry = headers.get("retry-after")
        if raw_retry:
            try:
                retry_after = float(raw_retry)
            except ValueError:
                retry_after = None
        return cls(
            status=status,
            code=str(error.get("code") or f"HTTP_{status}"),
            message=str(error.get("message") or payload),
            details=error.get("details"),
            retry_after=retry_after,
        )


class RateLimiter:
    """At most `per_minute` calls in any rolling 60-second window."""

    def __init__(
        self,
        per_minute: int,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.per_minute = per_minute
        self.clock = clock
        self.sleep = sleep
        self.calls: deque[float] = deque()

    def acquire(self) -> None:
        while True:
            now = self.clock()
            while self.calls and now - self.calls[0] >= 60.0:
                self.calls.popleft()
            if len(self.calls) < self.per_minute:
                self.calls.append(now)
                return
            wait = 60.0 - (now - self.calls[0]) + 0.01
            log.debug("rate limiter sleeping %.2fs", wait)
            self.sleep(wait)


Transport = Callable[[str, str, dict[str, str], bytes | None, float], tuple[int, Any, dict[str, str]]]


def urllib_transport(
    method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float
) -> tuple[int, Any, dict[str, str]]:
    request = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = response.status
            raw = response.read()
            response_headers = {k.lower(): v for k, v in response.headers.items()}
    except urllib.error.HTTPError as exc:
        status = exc.code
        raw = exc.read()
        response_headers = {k.lower(): v for k, v in (exc.headers or {}).items()}
    text = raw.decode("utf-8", errors="replace") if raw else ""
    try:
        payload = json.loads(text) if text else {}
    except json.JSONDecodeError:
        payload = {"raw": text}
    return status, payload, response_headers


class ApiClient:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        reads_per_minute: int = 90,
        writes_per_minute: int = 25,
        timeout: float = 15.0,
        max_attempts: int = 4,
        transport: Transport = urllib_transport,
        sleep: Callable[[float], None] = time.sleep,
        in_flight_wait: float = IN_FLIGHT_WAIT_SECONDS,
    ):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout
        self.max_attempts = max_attempts
        self.transport = transport
        self.sleep = sleep
        self.in_flight_wait = in_flight_wait
        self.reads = RateLimiter(reads_per_minute, sleep=sleep)
        self.writes = RateLimiter(writes_per_minute, sleep=sleep)

    def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        return self._request("GET", path, params=params)

    def post(self, path: str, body: dict[str, Any] | None = None) -> Any:
        return self._request("POST", path, body=body)

    def delete(self, path: str, body: dict[str, Any] | None = None) -> Any:
        return self._request("DELETE", path, body=body)

    def _url(self, path: str, params: dict[str, Any] | None) -> str:
        url = f"{self.base_url}/{path.lstrip('/')}"
        if params:
            clean = {k: v for k, v in params.items() if v is not None}
            if clean:
                url += "?" + urllib.parse.urlencode(clean)
        return url

    def _backoff(self, attempt: int) -> float:
        return min(8.0, 0.5 * 2 ** (attempt - 1)) + random.uniform(0, 0.25)

    def _request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
    ) -> Any:
        url = self._url(path, params)
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Accept": "application/json",
            "User-Agent": "predictions-cup-arb/0.1",
        }
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        limiter = self.reads if method in ("GET", "HEAD") else self.writes

        attempt = 0
        while True:
            attempt += 1
            limiter.acquire()
            try:
                status, payload, response_headers = self.transport(
                    method, url, headers, data, self.timeout
                )
            except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError) as exc:
                if attempt >= self.max_attempts:
                    raise ApiError(0, "NETWORK_ERROR", str(exc)) from exc
                delay = self._backoff(attempt)
                log.warning("%s %s network error (%s); retry in %.1fs", method, path, exc, delay)
                self.sleep(delay)
                continue

            if 200 <= status < 300:
                return payload

            error = ApiError.from_response(status, payload, response_headers)
            retryable = status in RETRYABLE_STATUS or error.code == "REQUEST_IN_FLIGHT"
            if retryable and attempt < self.max_attempts:
                if status == 429:
                    delay = min(60.0, error.retry_after or 60.0)
                elif error.code == "REQUEST_IN_FLIGHT":
                    delay = self.in_flight_wait
                else:
                    delay = self._backoff(attempt)
                log.warning("%s %s -> %s; retry in %.1fs", method, path, error, delay)
                self.sleep(delay)
                continue
            raise error
