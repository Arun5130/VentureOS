"""Atomic, shared fixed-window limits backed by Redis."""
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from hmac import digest

from redis import Redis
from redis.backoff import NoBackoff
from redis.exceptions import RedisError
from redis.retry import Retry

_CONSUME = """
local retry_after = 0
for i, key in ipairs(KEYS) do
    local limit = tonumber(ARGV[2 * i - 1])
    local duration = tonumber(ARGV[2 * i])
    local count = tonumber(redis.call('GET', key) or '0')
    if count >= limit then
        local remaining = redis.call('PTTL', key)
        if remaining < 0 then
            redis.call('PEXPIRE', key, duration)
            remaining = duration
        end
        retry_after = math.max(retry_after, remaining, 1)
    end
end
if retry_after > 0 then
    return retry_after
end
for i, key in ipairs(KEYS) do
    redis.call('INCR', key)
    if redis.call('PTTL', key) < 0 then
        redis.call('PEXPIRE', key, tonumber(ARGV[2 * i]))
    end
end
return 0
"""


@dataclass(frozen=True)
class Limit:
    requests: int
    window_seconds: int


@dataclass(frozen=True)
class Bucket:
    name: str
    subject: str
    limit: Limit


class RateLimited(Exception):
    def __init__(self, retry_after: int) -> None:
        self.retry_after = retry_after


class RateLimitUnavailable(Exception):
    """The rate limit could not be checked."""


class LeaseBusy(Exception):
    """Another request holds this short-lived Redis lease."""


class RateLimiter:
    def __init__(self, url: str | None, secret: str, namespace: str) -> None:
        self._secret = secret.encode()
        self._namespace = namespace
        self._redis = (
            Redis.from_url(url, socket_connect_timeout=1, socket_timeout=1, retry=Retry(NoBackoff(), 0))
            if url is not None else None
        )

    def _key(self, name: str, subject: str) -> str:
        encoded = digest(self._secret, b"rate-limit:" + subject.encode(), "sha256").hex()
        return f"{self._namespace}:{name}:{encoded}"

    def consume(self, *buckets: Bucket) -> None:
        if self._redis is None:
            raise RateLimitUnavailable
        keys = [self._key(bucket.name, bucket.subject) for bucket in buckets]
        limits = [value for bucket in buckets for value in (bucket.limit.requests, bucket.limit.window_seconds * 1000)]
        try:
            wait_ms = int(self._redis.eval(_CONSUME, len(keys), *keys, *limits))
        except RedisError as exc:
            raise RateLimitUnavailable from exc
        if wait_ms:
            raise RateLimited((wait_ms + 999) // 1000)

    @contextmanager
    def lease(self, name: str, subject: str, *, seconds: int) -> Iterator[None]:
        if self._redis is None:
            raise RateLimitUnavailable
        lock = self._redis.lock(self._key(f"lease:{name}", subject), timeout=seconds, blocking=False)
        try:
            acquired = lock.acquire()
        except RedisError as exc:
            raise RateLimitUnavailable from exc
        if not acquired:
            raise LeaseBusy
        try:
            yield
        finally:
            try:
                lock.release()
            except RedisError:
                # The lease has a TTL and a token, so release cannot unlock another request.
                pass

    def ready(self) -> bool:
        try:
            return self._redis is not None and bool(self._redis.ping())
        except RedisError:
            return False

    def close(self) -> None:
        if self._redis is not None:
            self._redis.close()
