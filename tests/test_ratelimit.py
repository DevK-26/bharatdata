"""The per-client rate limit and CORS. The limit is OFF for the rest of the suite (tests/conftest.py); each test
here switches it on with a small number. Redis is an in-process fake: nothing touches the network."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from fake_redis import FakeRedisServer, install as install_fake_redis
from bharatdata.api import ratelimit
from bharatdata.api.main import app, cors_origins

ORIGIN = {"Origin": "https://example.org"}


@pytest.fixture
def limited(monkeypatch):
    """The limit on, at 3 requests a minute, with every request counted as one client."""
    monkeypatch.setenv(ratelimit.LIMIT_ENV, "3")
    ratelimit.reset()
    return monkeypatch


@pytest.fixture
def client():
    return TestClient(app)


def hit(client, n, path="/openapi.json", **kwargs):
    return [client.get(path, **kwargs) for _ in range(n)]


# --- behaviour over HTTP -----------------------------------------------------------------------------------------

def test_requests_over_the_limit_get_429_with_a_clear_body_and_retry_after(limited, client):
    first = hit(client, 3)
    assert [r.status_code for r in first] == [200, 200, 200]
    assert [r.headers["X-RateLimit-Remaining"] for r in first] == ["2", "1", "0"]
    assert all(r.headers["X-RateLimit-Limit"] == "3" for r in first)
    blocked = client.get("/openapi.json")
    assert blocked.status_code == 429
    body = blocked.json()
    assert body["limit"] == 3 and body["window_seconds"] == 60 and 1 <= body["retry_after_seconds"] <= 60
    assert "rate limit exceeded" in body["detail"] and "3 requests per 60 seconds" in body["detail"]
    assert blocked.headers["Retry-After"] == str(body["retry_after_seconds"])
    assert blocked.headers["X-RateLimit-Remaining"] == "0"


def test_the_health_check_is_never_throttled(limited, client):
    assert all(r.status_code == 200 for r in hit(client, 10, "/health"))
    assert client.get("/openapi.json").status_code == 200  # and it did not use up the budget


def test_the_limit_is_per_client_and_a_forged_forwarded_for_cannot_dodge_it(limited, client):
    limited.setenv(ratelimit.PROXY_HOPS_ENV, "1")
    # one trusted proxy: the client is the LAST entry (the one the proxy appended); what a client puts first is ignored
    for forged in ("1.1.1.1", "2.2.2.2", "3.3.3.3", "4.4.4.4"):
        r = client.get("/openapi.json", headers={"X-Forwarded-For": f"{forged}, 9.9.9.9"})
    assert r.status_code == 429  # four "different" forged clients were one client, 9.9.9.9
    other = client.get("/openapi.json", headers={"X-Forwarded-For": "1.1.1.1, 8.8.8.8"})
    assert other.status_code == 200  # a genuinely different client has its own budget


def test_without_trusted_proxies_the_forwarded_for_header_is_ignored(limited, client):
    codes = [client.get("/openapi.json", headers={"X-Forwarded-For": f"10.0.0.{i}"}).status_code for i in range(4)]
    assert codes == [200, 200, 200, 429]  # the socket peer decides, not a header anyone can set


def test_zero_switches_the_limit_off_and_adds_no_headers(monkeypatch, client):
    monkeypatch.setenv(ratelimit.LIMIT_ENV, "0")
    responses = hit(client, 5)
    assert all(r.status_code == 200 and "X-RateLimit-Limit" not in r.headers for r in responses)


def test_a_garbage_setting_falls_back_to_the_generous_default(monkeypatch):
    monkeypatch.setenv(ratelimit.LIMIT_ENV, "lots")
    assert ratelimit.limit_per_minute() == ratelimit.DEFAULT_LIMIT == 120


def test_changing_the_setting_takes_effect_without_a_restart(limited, client):
    hit(client, 3)
    assert client.get("/openapi.json").status_code == 429
    limited.setenv(ratelimit.LIMIT_ENV, "1000")
    assert client.get("/openapi.json").status_code == 200


def test_the_default_limit_does_not_get_in_the_way_of_ordinary_use(monkeypatch, client):
    monkeypatch.delenv(ratelimit.LIMIT_ENV)
    ratelimit.reset()
    assert all(r.status_code == 200 for r in hit(client, 100))  # a person or a script paging through data


# --- the limiter itself: windows, Redis, falling back --------------------------------------------------------------

class Clock:
    def __init__(self, now=1_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


def test_the_window_rolls_over_and_the_client_may_try_again():
    clock = Clock(1_000_040.0)  # 1_000_020 is a window start (it is divisible by 60), so this is 20 s into one
    limiter = ratelimit.Limiter("", 2, clock=clock)
    assert [limiter.hit("a").allowed for _ in range(3)] == [True, True, False]
    denied = limiter.hit("a")
    assert denied.reset_seconds == 40 and denied.remaining == 0 and denied.backend == "memory"
    clock.now += 41
    assert limiter.hit("a").allowed is True


def test_counters_in_redis_are_shared_between_instances(monkeypatch):
    server = install_fake_redis(monkeypatch)
    clock = Clock()
    one, two = (ratelimit.Limiter("redis://fake/0", 3, clock=clock) for _ in range(2))
    results = [one.hit("a"), two.hit("a"), one.hit("a"), two.hit("a")]
    assert [r.allowed for r in results] == [True, True, True, False]
    assert all(r.backend == "redis" for r in results)
    (key,) = server.counters  # one counter for the one client in the one window
    assert key.startswith("bharatdata:rl:") and key.endswith(":a") and server.counters[key] == 4
    assert server.expiries[key] > 0  # it cleans itself up


def test_when_redis_fails_requests_still_succeed_and_redis_is_not_retried_on_every_request(monkeypatch):
    server = install_fake_redis(monkeypatch)
    clock = Clock()
    limiter = ratelimit.Limiter("redis://fake/0", 100, clock=clock)
    assert limiter.hit("a").backend == "redis"
    server.down = True
    calls_before = server.calls
    decisions = [limiter.hit("a") for _ in range(5)]
    assert all(d.allowed and d.backend == "memory" for d in decisions)  # degraded, not failed
    assert server.calls == calls_before + 1  # one failed attempt, then it left Redis alone
    assert limiter.backend == "memory"
    clock.now += ratelimit.REDIS_RETRY_SECONDS + 1
    server.down = False
    assert limiter.hit("a").backend == "redis" and limiter.backend == "redis"  # and it came back by itself


def test_the_memory_backend_is_bounded(monkeypatch):
    monkeypatch.setattr(ratelimit, "MAX_MEMORY_KEYS", 10)
    counter = ratelimit.MemoryCounter()
    for i in range(500):
        counter.hit(f"client-{i}", 1_000_000.0)
    assert len(counter._windows) <= 10


def test_a_malformed_redis_url_means_memory_not_a_crash():
    limiter = ratelimit.Limiter("this is not a url", 5)
    assert limiter.backend == "memory" and limiter.hit("a").allowed


def test_the_api_over_http_counts_in_redis_when_it_is_there(limited, client):
    server = install_fake_redis(limited)
    limited.setenv(ratelimit.REDIS_URL_ENV, "redis://fake:6379/0")
    ratelimit.reset()
    assert [r.status_code for r in hit(client, 4)] == [200, 200, 200, 429]
    assert sum(server.counters.values()) == 4


def test_the_api_over_http_keeps_serving_and_limiting_when_redis_is_down(limited, client):
    server = install_fake_redis(limited)
    server.down = True
    limited.setenv(ratelimit.REDIS_URL_ENV, "redis://fake:6379/0")
    ratelimit.reset()
    assert [r.status_code for r in hit(client, 4)] == [200, 200, 200, 429]  # still limited, in memory


# --- CORS --------------------------------------------------------------------------------------------------------------

def test_any_origin_may_read_the_public_api_but_never_with_credentials(client):
    response = client.get("/openapi.json", headers=ORIGIN)
    assert response.headers["access-control-allow-origin"] == "*"
    assert "access-control-allow-credentials" not in response.headers
    assert "X-RateLimit-Remaining" in response.headers["access-control-expose-headers"]


def test_a_preflight_for_a_get_is_allowed(client):
    response = client.options("/v1/datasets", headers={**ORIGIN, "Access-Control-Request-Method": "GET"})
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "*"
    assert "GET" in response.headers["access-control-allow-methods"]


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "PATCH"])
def test_a_preflight_for_a_write_is_refused(client, method):
    response = client.options("/v1/datasets", headers={**ORIGIN, "Access-Control-Request-Method": method})
    assert response.status_code == 400


def test_a_browser_page_cannot_send_the_admin_token_cross_origin(client):
    response = client.options("/admin/fetch-runs", headers={
        **ORIGIN, "Access-Control-Request-Method": "GET", "Access-Control-Request-Headers": "x-admin-token"})
    assert response.status_code == 400  # the preflight fails, so the browser never sends the real request


def test_a_429_is_readable_from_a_browser_because_it_carries_the_cors_headers(limited, client):
    hit(client, 3)
    blocked = client.get("/openapi.json", headers=ORIGIN)
    assert blocked.status_code == 429
    assert blocked.headers["access-control-allow-origin"] == "*"
    assert "Retry-After" in blocked.headers["access-control-expose-headers"]


def test_origins_can_be_restricted_by_setting(monkeypatch):
    assert cors_origins() == ["*"]
    monkeypatch.setenv("BHARATDATA_CORS_ORIGINS", " https://a.example , https://b.example ")
    assert cors_origins() == ["https://a.example", "https://b.example"]


def test_the_fake_redis_server_object_is_a_plain_store():
    assert FakeRedisServer().counters == {}
