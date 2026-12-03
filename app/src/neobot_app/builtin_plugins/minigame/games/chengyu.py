"""多人分轮成语接龙。AI 判断成语和语境读音，程序核对接法、管理回合并记分。"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from uuid import uuid4
from weakref import WeakValueDictionary

from ..parts.chengyu_reading import check_link
from ..parts.chengyu_table import ChengyuTable
from . import Game, GameRequest
from .bottle import split_head

#: 首轮每条积分，后续每轮递增，上限 3 分。
CHENGYU_STEP_SCORE = 1

#: 卡片文件名
CARD_FILENAME = "chengyu.png"

#: 卷轴上的程序状态文字（只可能是这几个常量之一，不含用户输入）
STATUS_START = "开局"
STATUS_PLAYING = "接龙中"
STATUS_PENDING = "待判定"
STATUS_DONE = "本局结束"
STATUS_ROUND_DONE = "本轮达标"

#: 卡片页脚（同样是程序常量，不含用户输入）
FOOTER_PLAYING = "用上个成语的尾音接下一个成语，读音和声调都要一致，全局不能重复"
FOOTER_PENDING = "正在核对成语和首尾读音，通过后计分"
FOOTER_CLOSED = "本局已结束；超时或未达成不扣分"
CONTINUE_HINT = "发送 /mg 成语接龙 继续，沿本轮最后一个成语接下一轮。"
NEW_GAME_HINT = "在群聊发送「/mg 成语接龙 群友对弈」发起报名，或发送「/mg 成语接龙 AI对弈」与 Bot 对弈。"
JUDGE_HINT = (
    "先确认用户提交的是成语，且本局各轮均未使用。按完整成语的实际语境核对"
    "上个成语末字与新成语首字的普通话读音和声调（同字、多音字也要核对）。"
    "符合规则才调用 minigame__chengyu_submit，传入本次报词背景中的 session_id、word、"
    "previous_word、previous_tail、current_head；"
    "previous_word 填实际上一条，后两项填各自在成语中的带声调拼音，如 li4。"
    "全局第一条不用验证上一词。AI 对弈时每次还需提交自己的应答词和接续读音。"
    "缺少本次报词的局号时，请玩家发送 /mg 成语接龙 <成语>。"
    "不要让玩家提供局号。以工具返回的结果向用户回报。"
)

#: 达成目标 N 的额外奖励 = N
CHENGYU_WIN_BONUS_RATIO = 1

#: describe() 里引用的默认护栏（实际取值以插件配置为准）
DEFAULT_MAX_STEPS = 10
DEFAULT_STEP_TIMEOUT_SECONDS = 60

HELP_TOKENS = ("帮助", "help", "规则", "?")
STOP_TOKENS = ("stop", "结束", "停止", "退出")
AI_MODE = "AI 对弈"
GROUP_MODE = "群友对弈"
MODE_TOKENS = {"ai": AI_MODE, "ai对弈": AI_MODE, "群友": GROUP_MODE, "群友对弈": GROUP_MODE}

#: 用于 mg_record.game_id 的玩法 id（服务层只用它做聚合）
GAME_ID = "chengyu"


@dataclass
class ChengyuSession:
    """一个会话内的进行中局面（进程内状态；护栏由程序给）。"""

    conversation_id: str
    target: int
    max_steps: int
    step_timeout_seconds: float
    started_by: int | str
    started_at: float
    last_submit_at: float
    session_id: str = field(default_factory=lambda: uuid4().hex)
    words: list[str] = field(default_factory=list)
    participants: set[str] = field(default_factory=set)
    finished: bool = False
    round_number: int = 1
    round_start: int = 0
    awaiting_continue: bool = False
    table: ChengyuTable | None = None

    @property
    def mode(self) -> str:
        return GROUP_MODE if self.table else AI_MODE

    @property
    def steps(self) -> int:
        entries = len(self.words) - self.round_start
        return entries // 2 if self.mode == AI_MODE else entries

    def turn_error(self, player: int | str | None) -> str:
        if self.table:
            return self.table.turn_error(str(player), len(self.words))
        if str(player) != str(self.started_by):
            return "本局由发起者与 AI 对弈，请让发起者接词。"
        return ""

    @property
    def step_score(self) -> int:
        return min(self.round_number, 3) * CHENGYU_STEP_SCORE

    @property
    def previous_word(self) -> str:
        return self.words[-1] if self.words else ""

    @property
    def judgment_context(self) -> str:
        previous = f"实际上一条是「{self.previous_word}」。" if self.previous_word else "这是全局第一条。"
        if self.table:
            rule = f"群友按报名顺序报词，AI 只裁判，不填 ai_word。{self.table.turn_hint(len(self.words))}"
        else:
            rule = (
                "本局由发起者与 AI 交替报词。核准玩家词后，同一次提交必须用 ai_word 给出你接的成语，"
                "用 word_tail 填玩家词末字读音、ai_head 填 AI 词首字读音。接词未通过时更正并重试。"
            )
        return f"{self.mode}。本局 session_id={self.session_id}。{previous}{rule}"

    def expired(self, now: float) -> bool:
        if self.table and self.table.recruiting:
            return now >= self.table.deadline
        return (now - self.last_submit_at) > float(self.step_timeout_seconds)

    @property
    def progress(self) -> str:
        return f"第 {self.round_number} 轮 · 第 {self.steps}/{self.target} 条"


@dataclass
class ChengyuCard:
    """成语接龙卡片所需的全部数据（HTML 与纯文本共用同一份）。"""

    title: str
    subtitle: str
    target: int
    steps: int
    max_steps: int
    step_timeout_seconds: float = DEFAULT_STEP_TIMEOUT_SECONDS
    status: str = STATUS_PLAYING
    words: list[str] = field(default_factory=list)
    word_pending: str = ""
    footer: str = ""
    round_number: int = 1
    step_score: int = CHENGYU_STEP_SCORE
    previous_word: str = ""


def build_card_text(card: ChengyuCard) -> str:
    """与图片版信息等价的纯文本卡片（渲染不可用时的降级）。"""
    lines = [card.title]
    if card.subtitle:
        lines.append(card.subtitle)
    lines.append(
        f"每轮最多 {card.max_steps} 步，每条 {int(card.step_timeout_seconds)} 秒，"
        f"本轮每条 +{card.step_score} 分，达标额外 +{card.target} 分"
    )
    if card.word_pending:
        lines.append(f"待判定：{card.word_pending}")
    if card.words:
        lines.append("本轮词录：" + " → ".join(card.words[-6:]))
    elif card.previous_word:
        lines.append(f"承接上轮：{card.previous_word}")
    if card.footer:
        lines.append(card.footer)
    return "\n".join(lines)


class ChengyuGame(Game):
    id = "chengyu"
    name = "成语接龙"
    aliases = ("接龙", "chengyu", "成语")
    summary = "按成语实际读音同声同调接龙，每轮达标后可继续挑战"
    tool_names = ("chengyu_submit",)

    def __init__(self) -> None:
        # 同一会话的提交、结束和续轮共用锁，闲置会话不保留锁。
        self._locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    @staticmethod
    def _session_key(request: GameRequest) -> str:
        return f"{request.kind}:{request.conversation_id}"

    def _lock(self, request: GameRequest) -> asyncio.Lock:
        return self._locks.setdefault(self._session_key(request), asyncio.Lock())

    def describe(self) -> str:
        return self.help_text() + "\n" + JUDGE_HINT

    def help_text(self, *, mode: str = "") -> str:
        return (
            "【成语接龙】\n"
            "用 /mg 成语接龙 AI对弈 与 Bot 轮流接词，或用 /mg 成语接龙 群友对弈 让不同群友接词。"
            "省略模式时群聊默认群友对弈，私聊默认 AI 对弈。用 /mg 成语接龙 <成语> 报词。"
            "群友局限时 5 分钟报名，用 /mg 成语接龙 加入 占席；至少两人后，"
            "由发起者用 /mg 成语接龙 开始 锁定名单，按报名顺序循环接词。"
            "只有玩家报词计步、得分。\n"
            "首个成语自由选择。此后按成语中的实际读法接龙，上一条尾字与下一条首字要同音同调，"
            "可以用不同的字。多音字按各自词义读，整局已经用过的成语不能再用。\n"
            "第 1 轮每条 +1 分，第 2 轮 +2 分，第 3 轮起 +3 分。每轮随机抽取目标条数 N，"
            "完成最后一条的人额外 +N 分。\n"
            "达标后用 /mg 成语接龙 继续，下一轮从上一轮尾词接起。"
            "默认每条 60 秒、每轮最多 10 步，超时（含等待续轮）或步数用尽即结束，已有积分保留。\n"
            "发起者或次级管理员可用 /mg stop 结束。"
        )

    def sessions(self, request: GameRequest) -> dict[str, ChengyuSession]:
        return request.runtime.chengyu_sessions

    def active_session(self, request: GameRequest) -> ChengyuSession | None:
        session = self.sessions(request).get(self._session_key(request))
        if session is None:
            return None
        if session.finished:
            return None
        if session.expired(request.runtime.monotonic()):
            self.close_session(request, session, reason="timeout")
            return None
        return session

    def close_session(self, request: GameRequest, session: ChengyuSession, *, reason: str) -> ChengyuSession:
        session.finished = True
        self.sessions(request).pop(self._session_key(request), None)
        request.runtime.note_session_closed(session, reason=reason)
        return session

    # ── 卡片 ────────────────────────────────────────────────────

    def session_card(
        self,
        session: ChengyuSession,
        *,
        status: str,
        word_pending: str = "",
        footer: str = "",
    ) -> ChengyuCard:
        """把一局会话整理成卡片数据（进度第 k/N 条即来自这里）。"""
        return ChengyuCard(
            title=self.name,
            subtitle=f"{session.mode} · {session.progress} · {status}",
            target=int(session.target),
            steps=int(session.steps),
            max_steps=int(session.max_steps),
            step_timeout_seconds=float(session.step_timeout_seconds),
            status=status,
            words=session.words[session.round_start :],
            round_number=session.round_number,
            step_score=session.step_score,
            previous_word=session.previous_word,
            word_pending=str(word_pending or ""),
            footer=footer,
        )

    async def deliver_card(self, request: GameRequest, card: ChengyuCard) -> str | None:
        """向本次命令或判定所属会话发送卷轴。"""
        from neobot_app.reply.sender import send_response_ok
        from neobot_contracts.models import ConversationRef
        from ..parts.chengyu_picture import render_chengyu_html

        try:
            png = await request.runtime.render_card(render_chengyu_html(card))
            if png:
                destination = ConversationRef(kind=request.kind, id=request.conversation_id)
                receipt = await request.runtime.ctx.send_image(destination, data=png, filename=CARD_FILENAME)
                if send_response_ok(receipt):
                    return None
        except Exception as exc:
            request.runtime.ctx.logger.warning(f"成语接龙卡片发送失败，降级为文本: {exc}")
        return build_card_text(card)

    # ── 命令入口 ────────────────────────────────────────────────

    async def run(self, request: GameRequest) -> str | None:
        head, rest = split_head(request)
        if head.lower() == "ai" and (rest == "对弈" or rest.startswith("对弈 ")):
            head, rest = "AI对弈", rest[2:].strip()
        if not rest and head in HELP_TOKENS:
            return self.help_text()
        if not rest and head in STOP_TOKENS:
            return await self.stop(request)

        async with self._lock(request):
            mode = MODE_TOKENS.get(head.lower())
            if mode == GROUP_MODE and request.kind != "group":
                return "群友对弈需要在群聊中开局。私聊可以用 /mg 成语接龙 AI对弈。"
            word = request.raw_args.strip() or " ".join(request.args)
            if mode:
                word = rest
            elif not rest and head in ("开始", "继续"):
                word = ""
            had_session = self._session_key(request) in self.sessions(request)
            session = self.active_session(request)
            player = str(request.user_id or "")
            if not player:
                return "未能识别玩家，请在当前会话重新发送命令。"
            if head in ("加入", "报名") and not rest:
                if session and session.table:
                    return session.table.join(player, request.user_name)
                return "当前没有可加入的群友对弈。请在群聊发送 /mg 成语接龙 群友对弈 发起报名。"
            if session and mode and session.mode != mode:
                return f"当前正在进行{session.mode}。请先结束本局，再开启{mode}。"
            if session is None and had_session and word:
                return "上一局成语接龙已超时，本次提交未记分。" + NEW_GAME_HINT
            if not rest and head == "继续":
                if session is None:
                    return "当前会话没有进行中的成语接龙。" + NEW_GAME_HINT
                if session.table:
                    if session.table.recruiting:
                        return session.table.invitation(request.runtime.monotonic())
                    if player not in session.table.players:
                        return "只有本局参赛者可以继续下一轮。"
                elif denied := session.turn_error(request.user_id):
                    return denied
                if not session.awaiting_continue:
                    return f"{session.progress}，达成目标后即可继续下一轮。"
                session.round_number += 1
                session.round_start = len(session.words)
                session.target = self._draw_target(request)
                session.last_submit_at = request.runtime.monotonic()
                session.awaiting_continue = False
                status = STATUS_START
            elif session is None:
                if request.kind == "group" and head == "开始" and not rest:
                    return "报名已过期或尚未发起。请发送 /mg 成语接龙 群友对弈 发起报名。"
                session = self.start_session(request, mode=mode)
                status = STATUS_START
            else:
                status = STATUS_PLAYING

            if session.table and session.table.recruiting:
                if head != "开始" or rest:
                    return session.table.invitation(request.runtime.monotonic())
                if denied := session.table.begin(player):
                    return denied
                session.last_submit_at = request.runtime.monotonic()
                status = STATUS_START

            if session.awaiting_continue:
                card = self.session_card(session, status=STATUS_ROUND_DONE, footer=CONTINUE_HINT)
                hint = CONTINUE_HINT
            elif word:
                if denied := session.turn_error(request.user_id):
                    return denied
                card = self.session_card(session, status=STATUS_PENDING, word_pending=word, footer=FOOTER_PENDING)
                hint = f"用户提交了「{word}」。{JUDGE_HINT}"
            else:
                footer = session.table.turn_hint(len(session.words)) if session.table else FOOTER_PLAYING
                card = self.session_card(session, status=status, footer=footer)
                hint = "说明目标与本轮计分，邀请玩家报一个成语。"
            situation = (
                f"{session.progress}（{card.status}），目标 {session.target} 条，"
                f"每条 +{session.step_score} 分，每轮最多 {session.max_steps} 步，"
                f"每条 {int(session.step_timeout_seconds)} 秒。"
            )
            situation += session.judgment_context

        fallback = await self.deliver_card(request, card)
        if fallback:
            situation += "\n" + fallback
        return self.need_agent(request, situation=situation, hint=hint)

    @staticmethod
    def _draw_target(request: GameRequest) -> int:
        config = request.config
        low = int(getattr(config, "chengyu_target_min", 3))
        high = int(getattr(config, "chengyu_target_max", 10))
        if high < low:
            low, high = high, low
        return int(request.runtime.rng().randint(low, high))

    def start_session(self, request: GameRequest, *, mode: str | None = None) -> ChengyuSession:
        config = request.config
        now = request.runtime.monotonic()
        mode = mode or (GROUP_MODE if request.kind == "group" else AI_MODE)
        session = ChengyuSession(
            table=ChengyuTable({str(request.user_id): request.user_name.strip()}, now + 300)
            if mode == GROUP_MODE
            else None,
            conversation_id=str(request.conversation_id),
            target=self._draw_target(request),
            max_steps=int(getattr(config, "chengyu_max_steps", DEFAULT_MAX_STEPS)),
            step_timeout_seconds=float(getattr(config, "chengyu_step_timeout_seconds", DEFAULT_STEP_TIMEOUT_SECONDS)),
            started_by=request.user_id or "",
            started_at=now,
            last_submit_at=now,
        )
        self.sessions(request)[self._session_key(request)] = session
        return session

    async def stop(self, request: GameRequest) -> str | None:
        """结束当前会话局：仅发起者或次级管理员。"""
        async with self._lock(request):
            session = self.active_session(request)
            if session is None:
                return "当前会话没有进行中的成语接龙。"
            if not self.can_stop(request, session):
                return "只有本局发起者或次级管理员可以结束这一局。"
            self.close_session(request, session, reason="stopped")
            card = self.session_card(session, status=STATUS_DONE, footer=FOOTER_CLOSED)
        fallback = await self.deliver_card(request, card)
        return fallback or f"本局成语接龙已结束（{session.progress}）。"

    def can_stop(self, request: GameRequest, session: ChengyuSession) -> bool:
        if str(request.user_id or "") == str(session.started_by or ""):
            return True
        ctx = request.command_ctx
        service = getattr(ctx, "service", None) if ctx is not None else None
        permissions = getattr(service, "permissions", None)
        checker = getattr(permissions, "can", None)
        if not callable(checker):
            return False
        try:
            from neobot_app.commands.model import PERM_SUB_ADMIN

            return bool(checker(request.user_id or 0, PERM_SUB_ADMIN))
        except Exception:
            return False

    # ── 提交（工具通道）────────────────────────────────────────

    async def submit(
        self,
        request: GameRequest,
        word: str,
        *,
        session_id: str = "",
        previous_word: str | None = None,
        previous_tail: str = "",
        current_head: str = "",
        ai_word: str = "",
        word_tail: str = "",
        ai_head: str = "",
    ) -> str:
        conversation_id = str(request.conversation_id or "").strip()
        if not conversation_id or not str(request.user_id or "").strip():
            return "缺少会话或提交者信息，请通过 /mg 成语接龙 <成语> 提交。"
        word = str(word or "").strip()
        async with self._lock(request):
            current = self.sessions(request).get(self._session_key(request))
            if current is not None and session_id != current.session_id:
                return "这次判定缺少有效的本局信息，请玩家重新发送 /mg 成语接龙 <成语>。"
            session = self.active_session(request)
            if session is None:
                return "当前没有进行中的成语接龙。" + NEW_GAME_HINT
            if session.awaiting_continue:
                return f"第 {session.round_number} 轮已达标。{CONTINUE_HINT}"
            if word in session.words:
                return f"「{word}」已在本局用过，请换一个成语。"
            if (previous_word or "") != session.previous_word:
                if session.previous_word:
                    return f"请按实际上一条「{session.previous_word}」重新核对读音后再提交。"
                return "本局还没有上一条，请核对局面后再提交首个成语。"
            if denied := session.turn_error(request.user_id):
                return denied
            error = check_link(session.previous_word, word, previous_tail, current_head)
            if error:
                return error
            ai_word = ai_word.strip()
            if session.mode == AI_MODE:
                if not ai_word:
                    return "AI 对弈须在 ai_word 中给出接在玩家词后的成语，再提交本回合。"
                if ai_word == word or ai_word in session.words:
                    return f"AI 接的「{ai_word}」已在本局用过，请换词后重新提交本回合。"
                if error := check_link(word, ai_word, word_tail, ai_head):
                    return f"AI 接词未通过：{error}请更正 AI 接词后重新提交本回合。"
            elif ai_word:
                return "群友对弈由玩家接词，请只提交玩家的成语。"

            reached = session.steps + 1 == session.target
            bonus = session.target * CHENGYU_WIN_BONUS_RATIO if reached else 0
            total = await request.service.record_chengyu_step(
                user_id=request.user_id,
                conversation_id=conversation_id,
                step_score=session.step_score,
                bonus=bonus,
            )
            session.words.append(word)
            if ai_word:
                session.words.append(ai_word)
            session.participants.add(str(request.user_id))
            session.last_submit_at = request.runtime.monotonic()
            status, footer = STATUS_PLAYING, FOOTER_PLAYING
            result = f"已记录「{word}」，{session.progress}，本条 +{session.step_score} 分。"
            if ai_word:
                result += f"AI 接「{ai_word}」。"
            if reached:
                session.awaiting_continue = True
                status, footer = STATUS_ROUND_DONE, CONTINUE_HINT
                result += f"达成目标！额外 +{bonus} 分。{CONTINUE_HINT}"
            elif session.steps >= session.max_steps:
                self.close_session(request, session, reason="steps_exhausted")
                status, footer = STATUS_DONE, FOOTER_CLOSED
                result += f"本轮 {session.max_steps} 步已经用满，本局结束。"
            elif session.table:
                footer = session.table.turn_hint(len(session.words))
                result += footer
            card = self.session_card(session, status=status, footer=footer)
            result += f"当前总分 {total}。"
        fallback = await self.deliver_card(request, card)
        return f"{result}\n{fallback}" if fallback else result

    def need_agent(self, request: GameRequest, *, situation: str, hint: str) -> str:
        if request.command_ctx is None:
            return f"{situation}\n{hint}"
        request.want_sync_reply()
        return request.runtime.interaction_background(game=self.name, request=request, situation=situation, hint=hint)


__all__ = [
    "CARD_FILENAME",
    "CHENGYU_STEP_SCORE",
    "CHENGYU_WIN_BONUS_RATIO",
    "FOOTER_CLOSED",
    "FOOTER_PENDING",
    "FOOTER_PLAYING",
    "STATUS_DONE",
    "STATUS_PENDING",
    "STATUS_PLAYING",
    "STATUS_START",
    "ChengyuCard",
    "ChengyuGame",
    "ChengyuSession",
    "GAME_ID",
    "HELP_TOKENS",
    "STOP_TOKENS",
    "build_card_text",
]
