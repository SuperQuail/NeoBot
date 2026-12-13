"""发送历史端口：把机器人已经发出去的消息写回会话上下文。

命令系统与插件通过适配器直发消息时，这些消息不会进入主回复管线的
``MessageQueue``，模型在下一轮就看不到「自己刚发过什么」，容易出现
重复查询、重复回复或前后矛盾。

本端口只负责「写入」这一侧：实现方负责入队、落盘、长度控制与脱敏，
调用方不需要（也不应该）接触 ``MessageQueue``。

约定：

- ``record`` 同步返回且**永不抛异常**——写历史失败绝不能反噬发送路径；
- 落盘由实现方调度为后台任务，调用方不等待数据库；
- ``kind`` 决定来源策略（命令回复 / 插件直发 / 通知），实现方据此读取配置。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol, runtime_checkable

from neobot_contracts.models import ConversationRef

#: 记录来源：命令回复 / 插件直发 / 只告知事实的通知（不对应真实发送）。
SentKind = Literal["command", "plugin", "note"]


@dataclass(frozen=True, slots=True)
class SentRecord:
    """一条「已经发出去」的消息。

    ``origin`` 是给模型与排障用的来源标记（如 ``command:大盘``、
    ``plugin:aki_stock``）；``message_id`` 是适配器返回的真实消息 id，
    拿不到时留空，记录方会在工具回执里标注 ``verified=false``。
    """

    conversation: ConversationRef
    text: str
    origin: str
    kind: SentKind = "command"
    #: 0 表示由实现方按通道解析默认账号。
    bot_account: int = 0
    message_id: str | int | None = None
    occurred_at: datetime | None = None
    #: 调用方是否显式要求写入/不写入；None 表示按配置默认策略。
    #: 显式 True 可以绕过来源默认值（但绕不过 disabled / never / 排除名单）。
    explicit: bool | None = None
    #: 是否是主动推送（定时任务、开播通知等），受 record_proactive 控制。
    proactive: bool = False
    #: 宿主强制写入的插件身份（不由 origin 解析，避免插件自定义 origin 绕过排除名单）。
    plugin: str = ""
    #: 是否核实过发送回执；None 表示由实现方按 message_id 推断。
    #: 插件手动补记自报的 message_id 不应被当成已核实。
    verified: bool | None = None


@runtime_checkable
class SentHistoryPort(Protocol):
    """发送历史写入端口。实现方保证不抛异常。"""

    def record(self, record: SentRecord) -> None: ...


class NullSentHistory:
    """未装配记录器时的空实现。"""

    def record(self, record: SentRecord) -> None:
        return None


__all__ = ["NullSentHistory", "SentHistoryPort", "SentKind", "SentRecord"]
