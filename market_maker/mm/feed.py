"""Minimal Supabase Realtime (Phoenix protocol) client over `websockets`.

Protocol, as used here:
  connect  wss://<project>.supabase.co/realtime/v1/websocket?apikey=<anonKey>&vsn=1.0.0
  join     {"topic": "realtime:<channel>", "event": "phx_join", "ref", "join_ref",
            "payload": {"config": {..., "private": true}, "access_token": <token>}}
  beat     {"topic": "phoenix", "event": "heartbeat", "payload": {}, "ref"}   every 25 s
  token    {"topic": "realtime:<channel>", "event": "access_token", "payload": {"access_token"}}
  receive  {"event": "broadcast", "topic": ..., "payload": {"event": "market_batch", "payload": {...}}}
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import time
from typing import Awaitable, Callable

import websockets

log = logging.getLogger(__name__)

OnMessage = Callable[[str, str, dict], None]          # (channel, event, payload)
OnState = Callable[["Connection", str], Awaitable[None] | None]


def socket_url(supabase_url: str, anon_key: str) -> str:
    base = supabase_url.replace("https://", "wss://").replace("http://", "ws://").rstrip("/")
    return f"{base}/realtime/v1/websocket?apikey={anon_key}&vsn=1.0.0"


def join_message(channel: str, token: str, ref: int) -> str:
    return json.dumps({
        "topic": f"realtime:{channel}", "event": "phx_join", "ref": str(ref), "join_ref": str(ref),
        "payload": {
            "config": {"broadcast": {"ack": False, "self": False},
                       "presence": {"key": "", "enabled": False},
                       "postgres_changes": [], "private": True},
            "access_token": token,
        },
    })


class Connection:
    def __init__(
        self,
        index: int,
        channels: list[str],
        url_provider: Callable[[], str],
        token_provider: Callable[[], str],
        on_message: OnMessage,
        on_state: OnState,
        heartbeat_s: float = 25.0,
        stale_s: float = 60.0,
    ):
        self.index = index
        self.channels = channels
        self.url_provider = url_provider
        self.token_provider = token_provider
        self.on_message = on_message
        self.on_state = on_state
        self.heartbeat_s = heartbeat_s
        self.stale_s = stale_s
        self.ws = None
        self.connected = False
        self.joined: set[str] = set()
        self.failed_joins: dict[str, str] = {}
        self.last_message = 0.0
        self.messages = 0
        self.reconnects = 0
        self._ref = 0
        self._join_refs: dict[str, str] = {}
        self._stop = False

    def _next_ref(self) -> int:
        self._ref += 1
        return self._ref

    async def _send(self, payload: str) -> None:
        if self.ws is not None:
            await self.ws.send(payload)

    async def refresh_token(self, token: str) -> None:
        for channel in list(self.joined):
            await self._send(json.dumps({
                "topic": f"realtime:{channel}", "event": "access_token",
                "payload": {"access_token": token}, "ref": str(self._next_ref()),
            }))

    async def _heartbeat(self) -> None:
        while True:
            await asyncio.sleep(self.heartbeat_s)
            await self._send(json.dumps({"topic": "phoenix", "event": "heartbeat",
                                         "payload": {}, "ref": str(self._next_ref())}))

    async def _handle(self, raw: str | bytes) -> None:
        self.last_message = time.time()
        self.messages += 1
        msg = json.loads(raw)
        topic = str(msg.get("topic") or "")
        channel = topic[len("realtime:"):] if topic.startswith("realtime:") else topic
        event = msg.get("event")
        payload = msg.get("payload") or {}
        if event == "phx_reply":
            ref = str(msg.get("ref"))
            if channel in self._join_refs and self._join_refs[channel] == ref:
                if payload.get("status") == "ok":
                    self.joined.add(channel)
                    self.failed_joins.pop(channel, None)
                else:
                    self.failed_joins[channel] = json.dumps(payload)[:300]
                    log.warning("join failed for %s: %s", channel, payload)
            return
        if event in ("phx_error", "phx_close"):
            self.joined.discard(channel)
            log.warning("socket %d: %s on %s", self.index, event, channel)
            self.on_message(channel, event, payload)
            return
        if event == "broadcast":
            self.on_message(channel, str(payload.get("event")), payload.get("payload") or {})
            return
        # "system", presence, etc.: informational only.

    async def run(self) -> None:
        backoff = 1.0
        while not self._stop:
            heartbeat = None
            try:
                url = self.url_provider()
                async with websockets.connect(url, max_size=2 ** 24, open_timeout=20) as ws:
                    self.ws, self.connected, backoff = ws, True, 1.0
                    self.joined.clear()
                    self._join_refs.clear()
                    token = self.token_provider()
                    for channel in self.channels:
                        ref = self._next_ref()
                        self._join_refs[channel] = str(ref)
                        await ws.send(join_message(channel, token, ref))
                        await asyncio.sleep(0.02)
                    self.last_message = time.time()
                    heartbeat = asyncio.create_task(self._heartbeat())
                    result = self.on_state(self, "connected")
                    if asyncio.iscoroutine(result):
                        await result
                    while True:
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=self.stale_s)
                        except asyncio.TimeoutError:
                            raise ConnectionError(f"no message for {self.stale_s:.0f}s")
                        await self._handle(raw)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # network errors, server closes, stale socket
                log.warning("socket %d disconnected: %s", self.index, exc)
            finally:
                if heartbeat:
                    heartbeat.cancel()
                self.ws, self.connected = None, False
                self.joined.clear()
            if self._stop:
                break
            self.reconnects += 1
            result = self.on_state(self, "disconnected")
            if asyncio.iscoroutine(result):
                await result
            delay = min(30.0, backoff) + random.uniform(0, 0.5)
            await asyncio.sleep(delay)
            backoff *= 2

    def stop(self) -> None:
        self._stop = True
