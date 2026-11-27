from functools import lru_cache

import redis

from app.core.config import settings


@lru_cache(maxsize=1)
def get_redis() -> redis.Redis:
    """全局共享的 Redis 连接（去重、报告存档都用它）。"""
    return redis.from_url(settings.redis_url, decode_responses=True)
