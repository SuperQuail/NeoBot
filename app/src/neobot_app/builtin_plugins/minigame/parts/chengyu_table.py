"""群友对弈的报名和席位顺序。会话锁由成语接龙入口持有。"""

from __future__ import annotations

from dataclasses import dataclass
from math import ceil
from typing import TYPE_CHECKING

from .utils import _sender_names

if TYPE_CHECKING:
    from ..games import GameRequest


def signup_name(request: GameRequest) -> str:
    card, nickname = _sender_names(getattr(request.command_ctx, "message", None))
    return card.strip() or nickname.strip() or request.user_name.strip()


@dataclass
class ChengyuTable:
    players: dict[str, str]
    deadline: float
    seats: tuple[str, ...] = ()

    @property
    def recruiting(self) -> bool:
        return not self.seats

    def invitation(self, now: float, *, room_id: str, host_name: str) -> str:
        remaining = max(0, ceil(self.deadline - now))
        return (
            f"「{host_name}」发起报名 · 房号 {room_id} · {len(self.players)} 人 · 剩余 {remaining} 秒\n"
            f"/mg 成语接龙 加入 {room_id}\n"
            "满 2 人后发起者开局：/mg 成语接龙 开始"
        )

    def join(self, player: str, name: str) -> str:
        if not self.recruiting:
            return "本局已经开始，参赛名单已锁定。"
        if player in self.players:
            return "你已报名，本局按报名顺序接龙。"
        self.players[player] = name.strip()
        return f"报名成功，当前共 {len(self.players)} 人。"

    def begin(self, player: str) -> str:
        if player != next(iter(self.players)):
            return "只有发起者可以开始本局。"
        if len(self.players) < 2:
            return "至少两名群友报名后才能开始。"
        self.seats = tuple(self.players)
        return ""

    def turn_hint(self, played: int) -> str:
        player = self.seats[played % len(self.seats)]
        name = self.players[player] or "未命名群友"
        return f"轮到「{name}」接龙。"

    def turn_error(self, player: str, played: int) -> str:
        if self.recruiting:
            return "群友对弈正在报名，请等待发起者开始。"
        if player != self.seats[played % len(self.seats)]:
            return self.turn_hint(played)
        return ""
