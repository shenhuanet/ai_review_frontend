from abc import ABC, abstractmethod


class Notifier(ABC):
    """通知渠道抽象：新增渠道只需实现 send()。"""

    @abstractmethod
    def send(self, title: str, markdown: str) -> None:
        """发送一条 Markdown 消息。实现方需自行吞掉异常，通知失败不影响主流程。"""


class NullNotifier(Notifier):
    """未配置任何渠道时的空实现（Null Object 模式）。"""

    def send(self, title: str, markdown: str) -> None:
        return None
