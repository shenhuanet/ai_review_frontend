import base64
import hashlib
import hmac
import logging
import time
import urllib.parse

import httpx

from app.notify.base import Notifier

logger = logging.getLogger(__name__)

_TIMEOUT = 10.0


class DingTalkNotifier(Notifier):
    """钉钉群机器人（markdown 消息）。支持加签校验。"""

    def __init__(self, webhook: str, secret: str = ""):
        self.webhook = webhook
        self.secret = secret
        # 实例本身被 notify/__init__ 的 lru_cache 复用，连接池跟着复用；
        # 用模块级 httpx.post 的话每次推送都要重开一次 TLS 握手。
        self._client = httpx.Client(timeout=_TIMEOUT)

    def _signed_url(self) -> str:
        if not self.secret:
            return self.webhook

        timestamp = str(round(time.time() * 1000))
        string_to_sign = f"{timestamp}\n{self.secret}"
        digest = hmac.new(
            self.secret.encode("utf-8"),
            string_to_sign.encode("utf-8"),
            hashlib.sha256,
        ).digest()
        sign = urllib.parse.quote_plus(base64.b64encode(digest))
        sep = "&" if "?" in self.webhook else "?"
        return f"{self.webhook}{sep}timestamp={timestamp}&sign={sign}"

    def send(self, title: str, markdown: str) -> None:
        payload = {
            "msgtype": "markdown",
            "markdown": {"title": title, "text": markdown},
        }
        try:
            resp = self._client.post(self._signed_url(), json=payload)
            resp.raise_for_status()
            data = resp.json()
            if data.get("errcode") != 0:
                logger.error("钉钉推送被拒绝: %s", data)
        except Exception:
            # 通知是旁路，失败只记日志，不打断审查任务
            logger.exception("钉钉推送失败: %s", title)
