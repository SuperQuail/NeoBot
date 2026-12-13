"""命令模型与权限常量。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Awaitable, Callable

if TYPE_CHECKING:
    from neobot_app.commands.service import CommandService

# 权限等级
PERM_EVERYONE = 0  # 所有人
PERM_SUB_ADMIN = 1  # 次级管理员(命令可增删)
PERM_SUPER_ADMIN = 2  # 超级管理员(仅配置增减)

_PERM_NAMES = {
    PERM_EVERYONE: "所有人",
    PERM_SUB_ADMIN: "次级管理员",
    PERM_SUPER_ADMIN: "超级管理员",
}


def permission_name(level: int) -> str:
    return _PERM_NAMES.get(level, f"等级{level}")


@dataclass
class CommandHandleResult:
    """命令处理结果。

    consumed=True:命令已处理,顶掉回复管线;
    background 非空:命令已处理,但需同步触发回复管线(结果作为背景内容)。
    """

    consumed: bool = False
    background: str | None = None
    #: 命令同步回复产生的发送记录。命令处理时先暂存，等入站消息入队后由
    #: 管线统一 flush，避免 transcript 里出现「先回复、后收到命令」的倒序。
    sent_records: list[Any] = field(default_factory=list)
    sync_reply_fallback: str = ""


@dataclass(frozen=True)
class ConfigSaveResult:
    """配置写回结果。

    命令层据此区分「真的写进磁盘并生效」与「看起来成功」：
    早期实现只返回字符串，写盘静默失败时命令照样回复成功，
    于是 /add_admin 加了管理员、重启后却没了。
    """

    ok: bool
    error: str = ""
    #: 写盘后回读到的次级管理员列表（规范化后的字符串）
    accounts: tuple[str, ...] = ()
    #: 是否已经把新配置热重载进当前进程（False 表示需重启生效）
    applied: bool = False
    #: 实际写入的配置文件路径（用于失败提示）
    path: str = ""


@dataclass
class CommandContext:
    """命令执行上下文。"""

    service: "CommandService"
    kind: str  # group / private
    conv_id: str  # 会话本地 ID（OneBot 群号/QQ 号，官方通道 openid），统一按字符串处理
    user_id: str | int
    command: Command
    raw_args: str
    args: list[str]
    at_qqs: list[str]  # at 目标的本地 ID 字符串（openid 或 QQ 数字字符串）
    message: Any = None
    #: 触发命令的 bot 账号（self_id）。命令回复写入上下文时用它标注发送者。
    bot_account: int = 0
    at_args_resolved: list[str] = field(default_factory=list)
    at_args_slots: tuple[int, ...] = ()
    #: 按次覆盖「结果交回复管线」：静态 Command.sync_reply 会把错误文案也交给 AI 改写，
    #: 因此 handler 只在本次确实需要 AI 生成回复时置 True（spec(5) §4.1 / D1）。
    sync_reply: bool = False
    #: 本次同步回复未能启动时，发给命令发起者的简短提示。
    sync_reply_fallback: str = ""

    async def reply(self, text: str) -> None:
        """向当前会话发送回复(群聊 at 发起者)。"""
        await self.service.reply_to(
            self.kind,
            self.conv_id,
            text,
            at_user_id=self.user_id,
            origin=f"command:{self.command.name}",
            bot_account=self.bot_account,
        )

    async def reply_plain(self, text: str) -> None:
        """向当前会话发送回复(不带 at)。"""
        await self.service.reply_to(
            self.kind,
            self.conv_id,
            text,
            at_user_id=None,
            origin=f"command:{self.command.name}",
            bot_account=self.bot_account,
        )


@dataclass
class Command:
    """一条命令定义。"""

    name: str
    description: str
    handler: Callable[[CommandContext], Awaitable[str | None]]
    permission: int = PERM_EVERYONE
    usage: str = ""
    params: tuple[tuple[str, str], ...] = ()  # (参数名, 说明),用于 /help <命令> 详情
    #: @ 用户通配符：这些参数位由消息里非 bot 的 @ 目标自动填入（按 @ 顺序）。
    #: 例：usage="<@用户> <QQ号> 或 self <QQ号>" 配 at_args=(0,)；self 只能写在槽位上。
    at_args: tuple[int, ...] = ()
    sync_reply: bool = False
    aliases: tuple[str, ...] = ()
    #: 提供者：空 = 本体内置命令；非空 = 插件名（/help 追加 [来源: <plugin>]）
    source: str = ""

    @property
    def display_name(self) -> str:
        return f"/{self.name}"

    @property
    def source_label(self) -> str:
        """插件来源标记；本体命令返回空串（spec(4) R26 / A65）。"""
        return f"[来源: {self.source}]" if self.source else ""

    @property
    def help_line(self) -> str:
        usage = f" {self.usage}" if self.usage else ""
        source = f" {self.source_label}" if self.source_label else ""
        return (
            f"{self.display_name}{usage} — {self.description}"
            f" [权限:{permission_name(self.permission)}]{source}"
        )

    def __post_init__(self) -> None:
        if not self.name or not self.name.strip():
            raise ValueError("命令名不能为空")
        if any(char.isspace() for char in self.name):
            raise ValueError(f"命令名不能包含空白: {self.name!r}")
