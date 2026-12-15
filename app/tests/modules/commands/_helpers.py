"""命令测试公共脚手架：最小 bot 配置与文本消息替身。

多个命令测试文件都需要同一份「权限名单 + bot 账号」与「OneBot 文本段」替身，
集中在这里，避免每个文件各抄一遍。
"""

from __future__ import annotations

from collections.abc import Iterable
from types import SimpleNamespace
from typing import Any

#: 测试里假定的机器人自己的账号
BOT = 88888


def bot_config(
    *,
    admin: Iterable[int] | None = None,
    sub: Iterable[int] | None = None,
    account: int = BOT,
    nick_name: str | None = None,
) -> SimpleNamespace:
    """最小 bot 配置替身：chat 权限名单 + bot 账号。"""
    bot = SimpleNamespace(account=account)
    if nick_name is not None:
        bot.nick_name = nick_name
    return SimpleNamespace(
        chat=SimpleNamespace(
            admin_accounts=list(admin or ()),
            sub_admin_accounts=list(sub or ()),
        ),
        bot=bot,
    )


def text_message(
    text: str,
    *,
    user_id: Any = 1,
    at_qqs: Iterable[Any] | None = None,
) -> SimpleNamespace:
    """最小文本消息替身（OneBot 段格式），at_qqs 依次追加 @ 段。"""
    segments: list[dict[str, Any]] = [{"type": "text", "data": {"text": text}}]
    for qq in at_qqs or ():
        segments.append({"type": "at", "data": {"qq": str(qq)}})
    return SimpleNamespace(user_id=user_id, message=segments)
