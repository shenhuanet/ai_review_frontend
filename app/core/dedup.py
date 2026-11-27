import logging

from app.core.redis import get_redis

logger = logging.getLogger(__name__)


def is_duplicate(scope: str, sha: str, ttl: int = 300) -> bool:
    """去重：ttl 秒内同一 (事件类型, commit) 只审一次。

    `scope` 区分事件来源（mr / push）。共用一个键会有个很难查的坑 —— 一次 push 判重
    之后，紧接着针对同一 SHA 打开的 MR 会被当成重复事件静默丢掉。
    """
    key = f"review:dup:{scope}:{sha}"
    try:
        return not get_redis().set(key, "1", nx=True, ex=ttl)
    except Exception:
        # Redis 故障时放行：判重不可用不该让 webhook 返回 500，那样 GitLab 会按投递
        # 失败反复重试，把一次故障放大成重试风暴。宁可多审一次。
        logger.exception("判重失败，放行本次: scope=%s sha=%s", scope, sha)
        return False
