"""A minimal in-process stand-in for the parts of redis-py the API uses (ping, INCR + EXPIRE in a pipeline).

There is no Redis server in the test environment and tests never touch the network, so the "Redis is present"
paths run against this. It is NOT evidence that the code works against a real Redis or Upstash: see the deploy notes.
"""

from __future__ import annotations

import redis


class FakeRedisServer:
    """The shared state two clients can both see, like one real server."""

    def __init__(self) -> None:
        self.counters: dict[str, int] = {}
        self.expiries: dict[str, int] = {}
        self.down = False
        self.calls = 0  # commands that reached the "server" (pings and pipelines)


class FakePipeline:
    def __init__(self, server: FakeRedisServer) -> None:
        self.server, self.queue = server, []

    def incr(self, key):
        self.queue.append(("incr", key))
        return self

    def expire(self, key, seconds):
        self.queue.append(("expire", key, seconds))
        return self

    def execute(self):
        self.server.calls += 1
        if self.server.down:
            raise redis.ConnectionError("fake redis is down")
        results = []
        for op, key, *rest in self.queue:
            if op == "incr":
                self.server.counters[key] = self.server.counters.get(key, 0) + 1
                results.append(self.server.counters[key])
            else:
                self.server.expiries[key] = rest[0]
                results.append(True)
        return results


class FakeRedis:
    def __init__(self, server: FakeRedisServer) -> None:
        self.server = server

    def ping(self):
        self.server.calls += 1
        if self.server.down:
            raise redis.ConnectionError("fake redis is down")
        return True

    def pipeline(self, transaction=True):
        return FakePipeline(self.server)

    def close(self):
        pass


def install(monkeypatch, server: FakeRedisServer | None = None) -> FakeRedisServer:
    """Make ``redis.Redis.from_url(...)`` return a client of ``server`` (a new one by default)."""
    server = server or FakeRedisServer()
    monkeypatch.setattr(redis.Redis, "from_url", classmethod(lambda cls, url, **kwargs: FakeRedis(server)))
    return server
