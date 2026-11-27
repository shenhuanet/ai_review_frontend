"""完整审查报告的存档。

钉钉只收到精简摘要，完整报告按 (project_id, sha) 存 Redis，
后续要回评到 push 的 commit 时可以直接取出来用。
"""

import logging

from app.core.config import settings
from app.core.redis import get_redis

logger = logging.getLogger(__name__)

_KEY = "review:report:{project_id}:{sha}"


def _key(project_id: int, sha: str) -> str:
    return _KEY.format(project_id=project_id, sha=sha)


def save_report(project_id: int, sha: str, report: str) -> None:
    if not sha or not report.strip():
        return
    try:
        get_redis().set(_key(project_id, sha), report, ex=settings.review_report_ttl)
    except Exception:
        # 存档是旁路，失败不影响审查主流程
        logger.exception("审查报告存档失败: project=%s sha=%s", project_id, sha)


def load_report(project_id: int, sha: str) -> str | None:
    try:
        return get_redis().get(_key(project_id, sha))
    except Exception:
        logger.exception("审查报告读取失败: project=%s sha=%s", project_id, sha)
        return None
