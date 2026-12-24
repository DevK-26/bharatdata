"""A per-client rate limit for the public API: generous, Redis-backed when Redis is there, honest when it is not.

Why it exists: the API is free and public, so one runaway script must not be able to starve everyone else (or
exhaust a free-tier database). It is a fixed-window counter per client, ``BHARATDATA_RATE_LIMIT_PER_MINUTE``
requests per 60 seconds (default 120; ``0`` switches the limit off). Past the limit the answer is ``429`` with a
JSON body that says what happened, plus ``Retry-After``. ``/health`` is exempt (platform probes must never be
throttled); every other path, ``/docs`` included, counts.

Backends
--------
* **Redis** (``REDIS_URL`` set and answering): counters are shared by every API instance and survive restarts.
* **Memory** (no ``REDIS_URL``, or Redis unreachable): counters live in this process only. That is a real
  limit on a single instance (the free hosting tier runs exactly one) but it is NOT shared between instances and
  resets on restart. The ``/health`` body says which backend is in use, so this is never silent.
  When Redis fails, the limiter falls back to memory for ``REDIS_RETRY_SECONDS`` and then tries Redis again, so a
  dead Redis costs one short timeout per retry window, not one per request.

Who is "a client" (``BHARATDATA_TRUSTED_PROXY_HOPS``)
----------------------------------------------------
Behind a reverse proxy the socket peer is the proxy, so every visitor would share one bucket. With
``BHARATDATA_TRUSTED_PROXY_HOPS=N`` the client is the N-th entry from the RIGHT of ``X-Forwarded-For`` (each
trusted proxy appends the address it received the request from, so entries to the right of the first untrusted one
cannot be forged by the client). ``0`` (the default) uses the socket peer, which is right for a direct connection.
If the header has fewer entries than N, the socket peer is used.
"""

from __future__ import annotations

import logging
import math
import os
import threading
import time
from dataclasses import dataclass
from typing import Any

import redis
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

log = logging.getLogger(__name__)

LIMIT_ENV = "BHARATDATA_RATE_LIMIT_PER_MINUTE"
PROXY_HOPS_ENV = "BHARATDATA_TRUSTED_PROXY_HOPS"
REDIS_URL_ENV = "REDIS_URL"
DEFAULT_LIMIT = 120
WINDOW_SECONDS = 60
EXEMPT_PATHS = frozenset({"/health"})
REDIS_RETRY_SECONDS = 30.0
REDIS_TIMEOUT_SECONDS = 0.5
MAX_MEMORY_KEYS = 50_000  # a bound on memory, not a policy: see MemoryCounter.hit


def redis_url() -> str:
    return os.environ.get(REDIS_URL_ENV, "").strip()


def _int_env(name: str, default: int, minimum: int = 0) -> int:
    raw = os.environ.get(name, "").strip()
    try:
        return max(int(raw), minimum)
    except ValueError:
        return default


def limit_per_minute() -> int:
    return _int_env(LIMIT_ENV, DEFAULT_LIMIT)


@dataclass(frozen=True)
class Decision:
    allowed: bool
    limit: int
    remaining: int
    reset_seconds: int  # until the current window ends
    backend: str  # "redis" | "memory"


class MemoryCounter:
    """Fixed-window counters held in this process."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._windows: dict[str, tuple[int, int]] = {}  # key -> (window index, count)

    def hit(self, key: str, now: float) -> int:
        window = int(now // WINDOW_SECONDS)
        with self._lock:
            if len(self._windows) >= MAX_MEMORY_KEYS:
                # Forget expired windows; if the table is STILL full (a flood of distinct clients) start over:
                # the limit then loosens for one window, which beats unbounded memory on a small instance.
                self._windows = {k: v for k, v in self._windows.items() if v[0] == window}
                if len(self._windows) >= MAX_MEMORY_KEYS:
                    self._windows.clear()
            seen_window, count = self._windows.get(key, (window, 0))
            count = count + 1 if seen_window == window else 1
            self._windows[key] = (window, count)
            return count


class Limiter:
    """Counts requests per client key; picks Redis or memory per call and remembers when Redis failed."""

    def __init__(self, url: str, limit: int, clock=time.time) -> None:
        self.limit = limit
        self._clock = clock
        self._memory = MemoryCounter()
        self._redis: redis.Redis | None = None
        self._redis_down_until = 0.0
        if url:
            try:
                self._redis = redis.Redis.from_url(
                    url, socket_connect_timeout=REDIS_TIMEOUT_SECONDS, socket_timeout=REDIS_TIMEOUT_SECONDS
                )
            except ValueError:  # malformed REDIS_URL: say so once, run on memory
                log.error("REDIS_URL is not a valid Redis URL; rate limiting falls back to memory")

    @property
    def backend(self) -> str:
        if self._redis is None or self._clock() < self._redis_down_until:
            return "memory"
        return "redis"

    def hit(self, client: str) -> Decision:
        now = self._clock()
        window = int(now // WINDOW_SECONDS)
        reset = max(1, math.ceil((window + 1) * WINDOW_SECONDS - now))
        count, backend = None, "memory"
        if self._redis is not None and now >= self._redis_down_until:
            try:
                key = f"bharatdata:rl:{window}:{client}"
                pipe = self._redis.pipeline(transaction=False)
                pipe.incr(key)
                pipe.expire(key, WINDOW_SECONDS * 2)  # the window is over after 60 s; the slack covers clock skew
                count, backend = int(pipe.execute()[0]), "redis"
            except Exception as exc:  # redis.RedisError, OSError, a bad reply ...: degrade, do not fail the request
                self._redis_down_until = now + REDIS_RETRY_SECONDS
                log.warning("rate limit: Redis failed (%s); counting in memory for %.0fs", type(exc).__name__, REDIS_RETRY_SECONDS)
        if count is None:
            count = self._memory.hit(client, now)
        return Decision(count <= self.limit, self.limit, max(self.limit - count, 0), reset, backend)


_state_lock = threading.Lock()
_limiter: tuple[tuple[str, int], Limiter] | None = None


def get_limiter() -> Limiter | None:
    """The process-wide limiter for the CURRENT settings, or None when the limit is off.

    Settings are read from the environment on every call, so a changed setting takes effect without a restart.
    A change of URL or limit starts fresh counters.
    """
    global _limiter
    limit = limit_per_minute()
    if limit <= 0:
        return None
    key = (redis_url(), limit)
    with _state_lock:
        if _limiter is None or _limiter[0] != key:
            _limiter = (key, Limiter(*key))
        return _limiter[1]


def reset() -> None:
    """Forget every counter and the Redis-failure memory (tests; also a clean slate after reconfiguring)."""
    global _limiter
    with _state_lock:
        _limiter = None


def describe(redis_status: str) -> dict[str, Any]:
    """The ``rate_limit`` section of ``/health``. ``redis_status`` is the health probe's verdict on Redis."""
    limit = limit_per_minute()
    if limit <= 0:
        return {"backend": "disabled", "per_minute": None}
    backend = "redis" if redis_status == "ok" else "memory"
    return {"backend": backend, "per_minute": limit}


def client_key(scope: Scope) -> str:
    """The address the limit is counted against: see the module docstring."""
    peer = (scope.get("client") or ("unknown", 0))[0]
    hops = _int_env(PROXY_HOPS_ENV, 0)
    if hops <= 0:
        return peer
    forwarded = [part.strip() for part in Headers(scope=scope).get("x-forwarded-for", "").split(",") if part.strip()]
    return forwarded[-hops] if len(forwarded) >= hops else peer


class RateLimitMiddleware:
    """Pure ASGI middleware: 429 past the limit, ``X-RateLimit-*`` headers on everything it counts."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # CORS preflights (OPTIONS) are answered by the CORS layer outside this one and never reach here.
        if scope["type"] != "http" or scope["path"] in EXEMPT_PATHS:
            await self.app(scope, receive, send)
            return
        limiter = get_limiter()
        if limiter is None:
            await self.app(scope, receive, send)
            return
        decision = await run_in_threadpool(limiter.hit, client_key(scope))
        headers = {
            "X-RateLimit-Limit": str(decision.limit),
            "X-RateLimit-Remaining": str(decision.remaining),
            "X-RateLimit-Reset": str(decision.reset_seconds),
        }
        if not decision.allowed:
            body = {
                "detail": (
                    f"rate limit exceeded: at most {decision.limit} requests per {WINDOW_SECONDS} seconds per "
                    f"client; retry in {decision.reset_seconds} seconds"
                ),
                "limit": decision.limit,
                "window_seconds": WINDOW_SECONDS,
                "retry_after_seconds": decision.reset_seconds,
            }
            await JSONResponse(body, status_code=429, headers={**headers, "Retry-After": str(decision.reset_seconds)})(
                scope, receive, send
            )
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                response_headers = MutableHeaders(scope=message)
                for name, value in headers.items():
                    response_headers[name] = value
            await send(message)

        await self.app(scope, receive, send_with_headers)
