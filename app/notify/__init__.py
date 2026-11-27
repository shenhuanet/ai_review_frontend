from functools import lru_cache

from app.core.settings_store import effective
from app.notify.base import Notifier, NullNotifier
from app.notify.dingtalk import DingTalkNotifier
from app.notify.report import ReviewSummary, build_notification, render_notification, summarize


@lru_cache(maxsize=16)
def _notifier(webhook: str, secret: str) -> Notifier:
    """按 (webhook, secret) 缓存实例。

    不能退回无参单例：项目可覆盖钉钉目标，而全局目标又能在后台随时改，
    按目标缓存才能让新目标立刻生效、又不必每次新建连接。
    """
    if not webhook:
        return NullNotifier()
    return DingTalkNotifier(webhook, secret)


def get_notifier(webhook: str | None = None, secret: str | None = None) -> Notifier:
    """取通知渠道；不传参时用全局配置（保留旧调用方式）。"""
    if webhook is None:
        eff = effective()
        webhook, secret = eff.dingtalk_webhook, eff.dingtalk_secret
    return _notifier(webhook or "", secret or "")


__all__ = [
    "Notifier",
    "NullNotifier",
    "DingTalkNotifier",
    "ReviewSummary",
    "build_notification",
    "render_notification",
    "summarize",
    "get_notifier",
]
