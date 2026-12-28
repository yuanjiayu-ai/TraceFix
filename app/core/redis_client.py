"""Redis client and atomic Lua-based sliding-window rate limiter."""

from __future__ import annotations

import asyncio
import time
import uuid
from collections import deque
from dataclasses import dataclass

from redis.asyncio import Redis

# 面试高频知识点：为什么滑动窗口限流必须用 Lua 脚本而不是在 Python 里分步调 Redis？
# 如果在应用层先 ZREMRANGEBYSCORE，再 ZCARD，最后 ZADD：
# 并发请求到达时，两个协程可能同时读到 ZCARD < limit，然后双双执行 ZADD，导致限流超卖。
# Redis 执行单段 Lua 脚本是原子性的，能彻底消除并发竞态。
#
# 另外一个高频细节：为什么 member 要拼接 uuid 而不是只用时间戳 now_ms？
# 因为 Redis ZSET 的 member 必须唯一。同一毫秒内如果有 2 个并发请求到达，
# 只用 now_ms 当 member 会触发覆盖更新，导致第二个请求被漏计！
SLIDING_WINDOW_LUA = """
local key = KEYS[1]
local now_ms = tonumber(ARGV[1])
local window_ms = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])
local member = ARGV[4]

local window_start = now_ms - window_ms
redis.call('ZREMRANGEBYSCORE', key, '-inf', window_start)

local current = redis.call('ZCARD', key)
if current >= limit then
    local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
    local retry_after = 0
    if #oldest >= 2 then
        retry_after = math.max(0, tonumber(oldest[2]) + window_ms - now_ms)
    end
    return {0, 0, retry_after}
end

redis.call('ZADD', key, now_ms, member)
redis.call('PEXPIRE', key, window_ms)
return {1, limit - current - 1, 0}
"""


@dataclass(slots=True)
class RateLimitResult:
    allowed: bool
    remaining: int
    retry_after_ms: int


class RedisSlidingWindowLimiter:
    """Production sliding-window rate limiter backed by Redis ZSET + Lua."""

    def __init__(self, redis_client: Redis, limit: int, window_seconds: int):
        self.redis = redis_client
        self.limit = limit
        self.window_ms = window_seconds * 1000
        self._script = self.redis.register_script(SLIDING_WINDOW_LUA)

    async def allow(self, subject: str) -> RateLimitResult:
        now_ms = int(time.time() * 1000)
        member = f"{now_ms}:{uuid.uuid4().hex}"
        key = f"ratelimit:sw:{subject}"

        allowed, remaining, retry_after_ms = await self._script(
            keys=[key],
            args=[now_ms, self.window_ms, self.limit, member],
        )
        return RateLimitResult(
            allowed=bool(allowed),
            remaining=int(remaining),
            retry_after_ms=int(retry_after_ms),
        )


class InMemorySlidingWindowLimiter:
    """Local dev fallback limiter when DEV_IN_MEMORY_MODE=true (no Redis needed)."""

    def __init__(self, limit: int, window_seconds: int):
        self.limit = limit
        self.window_ms = window_seconds * 1000
        self._buckets: dict[str, deque[int]] = {}
        self._lock = asyncio.Lock()

    async def allow(self, subject: str) -> RateLimitResult:
        now_ms = int(time.time() * 1000)
        window_start = now_ms - self.window_ms

        async with self._lock:
            bucket = self._buckets.setdefault(subject, deque())
            while bucket and bucket[0] <= window_start:
                bucket.popleft()

            if len(bucket) >= self.limit:
                retry_after = max(0, bucket[0] + self.window_ms - now_ms)
                return RateLimitResult(
                    allowed=False, remaining=0, retry_after_ms=retry_after
                )

            bucket.append(now_ms)
            return RateLimitResult(
                allowed=True,
                remaining=self.limit - len(bucket),
                retry_after_ms=0,
            )
