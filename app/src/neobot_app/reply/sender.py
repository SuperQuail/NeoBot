"""ReplySender —— 负责格式化并发送回复消息，支持冷却、分段与图片。"""

from __future__ import annotations


import asyncio
import inspect
import re
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from neobot_contracts.models import ConversationRef, IncomingMessage
from neobot_contracts.ports.logging import Logger, NullLogger
from neobot_contracts.ports.runtime_event import RuntimeEnvelope
from neobot_contracts.time_context import now_utc

from neobot_app.message.queue import SelfSentToolCall
from neobot_app.message.history_recorder import (
    SentAction,
    SentActionLog,
    conversation_target_label,
    current_sent_action_call_id,
    mark_sent_action_recorded,
    sent_action_note,
)
from neobot_app.message.self_sent import (
    build_self_sent_message,
    next_self_sent_message_id,
    self_sent_event_id,
    tool_call_payload,
)
from neobot_app.reply.debug import DebugHelper
from neobot_app.reply.event import ReplyState
from neobot_app.reply.output_guard import clean_segments, clean_text, should_drop
from neobot_app.reply.orchestrator_parts.tool_text import _redacted_error_text
from neobot_app.reply.postprocess import ReplySplitPreview, process_reply_text
from neobot_app.bot_accounts import primary_bot_account
from neobot_app.message.addressing import is_addressed_to_bot
from neobot_app.utils.media_sender import prepare_image_segment, send_image
from neobot_app.time_context import monotonic_seconds


def send_response_ok(result: Any) -> bool:
    """适配器 SendMsgResponse 是否真正成功；失败响应不能被当成已发送。"""
    if result is False or result is None:
        return False
    status = getattr(result, "status", None)
    if status is None and isinstance(result, dict):
        status = result.get("status")
    return status != "failed"


def _target_label(conv_ref: ConversationRef | None) -> str:
    """会话的短标签（写进历史注记的「（目标）」）。"""
    return conversation_target_label(conv_ref)


def _resolve_call_id(call_id: str) -> str:
    """真实 tool_call id：显式传入优先，其次当前工具调用上下文。"""
    return str(call_id or "") or current_sent_action_call_id()

#: 模型常在正文里再写一遍「@昵称」；已经通过 mention_qqs 发真实 @ 时需要去掉，
#: 否则客户端会出现「@唐天 @ 唐天 喵」这种重复假 @。
_LEADING_MENTION_TEXT = re.compile(
    r"^\s*(?:(?:@\s*[^\s@]+)[\s,，:：]*\s*)+", re.UNICODE
)

_MARKDOWN_RENDER_TIMEOUT_SECONDS = 60.0

#: Markdown 转图片的队列索引里附带的来源标注长度（字符）。
_MARKDOWN_INDEX_SOURCE_CHARS = 40


@dataclass
class SelfSentSink:
    """Bot 自身发言的入队去处（源队列 + 管线快照 + 队列键）。

    `ReplySender` 的所有真实发送点都用它把「刚才真发出去的东西」写回队列，
    这样回复管线因寿命耗尽 / 挂起恢复 / 软重启而重新组装提示词时，
    assistant 块不会凭空消失（fix(2) 的统一入队通道）。

    `call_id` 是本轮 Agno 的真实 tool_call id：写进 self-sent 记录后，重建历史
    里的 `tool_call_id` 与会话里那条 tool_call 完全一致，`known_prefix` 才不会
    从第一条自身发言起失配（失配会让整段历史被当成新消息重复投喂）。
    """

    queue: Any = None
    snapshot: Any = None
    queue_key: str = ""
    on_delivered: Callable[[], None] | None = None
    call_id: str = ""

    @property
    def usable(self) -> bool:
        return self.queue is not None and bool(self.queue_key)


#: Bot 自身消息落盘用的默认 UoW 工厂（惰性创建；见 _default_self_sent_uow_factory）。
_DEFAULT_SELF_SENT_UOW_FACTORY: Any = None
_DEFAULT_SELF_SENT_UOW_FACTORY_RESOLVED = False


def _default_self_sent_uow_factory() -> Any:
    """惰性创建写入 Bot 自身消息用的 UoW 工厂。

    ReplySender 由 orchestrator 构建，拿不到 bootstrap 的共享 uow_factory；
    这里按需打开同一份 SQLite 文件（WAL + busy_timeout，与主库同源），
    复用既有 MessageData 表与仓库，不新建表、不引入新依赖。
    解析结果（含失败）只结算一次：失败后不再重试，避免每条回复都付出
    建引擎/建连接的异常成本。
    """
    global _DEFAULT_SELF_SENT_UOW_FACTORY, _DEFAULT_SELF_SENT_UOW_FACTORY_RESOLVED
    if _DEFAULT_SELF_SENT_UOW_FACTORY_RESOLVED:
        return _DEFAULT_SELF_SENT_UOW_FACTORY
    _DEFAULT_SELF_SENT_UOW_FACTORY_RESOLVED = True
    try:
        from neobot_app.assembly.storage import build_storage
        from neobot_app.core import DATA_DIR

        _engine, factory = build_storage(db_path=DATA_DIR / "neobot.db")
    except Exception:
        _DEFAULT_SELF_SENT_UOW_FACTORY = None
        return None
    _DEFAULT_SELF_SENT_UOW_FACTORY = factory
    return factory


class ReplySender:
    """将回复文本格式化为消息分段，并按冷却节奏发送。

    从 ReplyOrchestrator 中抽取而来，以便将发送职责与调度、
    引擎逻辑和调试记录相分离。
    """

    def __init__(
        self,
        *,
        adapter: Any,
        file_server: Any,
        config: Any = None,
        bot_name: str = "Bot",
        emoji_service: Any = None,
        markdown_image_converter: Any = None,
        debug_helper: DebugHelper | None = None,
        runtime_events: Any = None,
        io_timeout_seconds: float = 30.0,
        sentence_cooldown_seconds: float = 2.0,
        private_chat_sentence_cooldown_seconds: float = 2.0,
        long_reply_max_length: int = 300,
        long_reply_max_sentence_count: int = 12,
        long_reply_fallback_template: str = "{bot_name}懒得和你说道理，你不配听",
        enable_ai_reply_regenerate: bool = True,
        provider: Any = None,
        balance_checker: Any = None,
        logger: Logger | None = None,
        self_sent_uow_factory: Any = None,
        image_registrar: Any = None,
    ) -> None:
        self._adapter = adapter
        self._file_server = file_server
        self._config = config
        self._bot_name = bot_name
        self._emoji_service = emoji_service
        self._markdown_image_converter = markdown_image_converter
        self._debug_helper = debug_helper or DebugHelper()
        self._runtime_events = runtime_events
        self._io_timeout_seconds = io_timeout_seconds
        self._sentence_cooldown = sentence_cooldown_seconds
        self._private_sentence_cooldown = private_chat_sentence_cooldown_seconds
        self._long_reply_max_length = long_reply_max_length
        self._long_reply_max_sentence_count = long_reply_max_sentence_count
        self._long_reply_fallback_template = long_reply_fallback_template
        self._enable_ai_reply_regenerate = enable_ai_reply_regenerate
        self._provider = provider
        self._balance_checker = balance_checker
        self._logger = logger or NullLogger()
        self._last_sentence_time: dict[str, float] = {}
        #: Bot 自身消息落盘用的 UoW 工厂；None 时惰性回退到默认存储（见模块顶部）。
        self._self_sent_uow_factory = self_sent_uow_factory
        #: 持有未完成的落盘任务引用，避免 asyncio 任务被 GC 提前回收。
        self._self_sent_persist_tasks: set[asyncio.Task[None]] = set()
        #: 把「本地文件 → temp 图库(tmp_xxx)」的最小登记入口（
        #: CreatorImageService.register_local_image）。缺失时索引退化为 file: 路径。
        self._image_registrar = image_registrar

    # ── 状态流转 ────────────────────────────────────────────────

    @staticmethod
    def _enter_sending(event: Any) -> None:
        """进入发送态；群聊已 COMPLETED 时允许再次发送。

        模型经常在同一轮里连续调用多次 send_reply。群聊首次发送后事件已经是
        终态 COMPLETED，第二次再 transition(SENDING) 会抛「非法状态转换」，
        结果是第二条消息被吞掉、模型还被告知工具失败，并为了补救再多跑一轮。

        只对 COMPLETED 放开：其它非法前置状态（PENDING/BUILDING_PROMPT）以及
        FAILED/CANCELLED 仍照旧抛错，避免把真正的状态机缺陷一起吞掉。
        """
        if event.state is ReplyState.COMPLETED:
            return
        event.transition(ReplyState.SENDING)

    @staticmethod
    def _leave_sending(event: Any, conversation_kind: str) -> None:
        """发送完成后回到生成态；只有 agent 管线真正结束才进入 COMPLETED。

        普通模式仍按原样：群聊发送后即可结束（由 ModesMixin 收尾）。
        agent 模式下 send_reply 只是普通工具，发出消息后还要继续执行工具，
        因此不能先把事件标成 COMPLETED。
        """
        if event.state is not ReplyState.SENDING:
            return
        target = (
            ReplyState.GENERATING
            if conversation_kind == "private" or getattr(event, "mode", "") == "agent"
            else ReplyState.COMPLETED
        )
        try:
            event.transition(target)
        except RuntimeError:
            pass

    # ── public API (also used by engine) ────────────────────────

    async def send_official_markdown(
        self,
        event: Any,
        content: str,
        *,
        reply_to_message_id: int | None = None,
        proactive: bool = False,
        at_everyone: bool = False,
        commands: list[dict] | None = None,
    ) -> Any:
        """发送一条官方 Markdown 消息；不切分、不降级，失败原样返回。

        at_everyone/commands 是结构化参数（工具层已校验），随段一起交给适配器
        按官方协议拼装；content 里的同名标签会被适配器转义成普通文字。
        """
        conv_ref = event.conversation_ref
        if conv_ref is None:
            raise ValueError("ReplyEvent.conversation_ref is None")
        data: dict[str, Any] = {"content": content}
        if at_everyone:
            data["at_everyone"] = True
        if commands:
            data["commands"] = list(commands)
        segments: list[dict] = []
        if reply_to_message_id is not None:
            segments.append({"type": "reply", "data": {"id": str(reply_to_message_id)}})
        segments.append({"type": "official_markdown", "data": data})
        return await self.send_with_timeout(
            conv_ref, segments, channel="official", proactive=proactive
        )

    def _event_is_addressed(self, event: Any) -> bool:
        """本轮是否因被 @ 触发：被 @ 的回复固定在来源通道，不再切到 OneBot/官方。"""
        message = getattr(event, "message", None)
        if message is None:
            return False
        try:
            return bool(is_addressed_to_bot(message, self._config))
        except Exception:
            return False

    def _preferred_linked_group_target(
        self, conversation_ref: ConversationRef, channel: str | None
    ) -> tuple[ConversationRef, str | None]:
        """已人工 link 且两通道都在线的群：默认 OneBot，OneBot 不可用再走官方。

        同一群在两通道的本地会话 id 不同（OneBot 真实群号 / 官方 openid），所以
        换通道时必须同时换 ConversationRef.id。映射来自 /linkgroup 的人工绑定，
        不再由「ID 是不是纯数字」推断通道可用性（openid 不是数字）。
        """
        if conversation_ref.kind != "group" or not channel:
            return conversation_ref, channel
        from neobot_app.user_identity import group_number_for, openid_for_group

        source_channel = str(channel).strip().casefold()
        if source_channel == "onebot":
            real_group = str(conversation_ref.id).strip()
        else:
            real_group = str(group_number_for(conversation_ref.id, source_channel) or "")
        if not real_group:
            return conversation_ref, channel
        official_id = openid_for_group(real_group, "official")
        if not official_id:
            return conversation_ref, channel
        connected = getattr(self._adapter, "connected_channels", None)
        if connected is None:
            return conversation_ref, channel
        if "onebot" in connected:
            return ConversationRef(kind="group", id=real_group), "onebot"
        if "official" in connected:
            return ConversationRef(kind="group", id=str(official_id)), "official"
        return conversation_ref, channel

    async def send_with_timeout(
        self,
        conversation_ref: ConversationRef,
        payload: object,
        channel: str | None = None,
        *,
        proactive: bool = False,
    ) -> Any:
        envelope = RuntimeEnvelope(
            kind="reply_lifecycle",
            stage="message.send.before",
            source="app.reply",
            target=f"{conversation_ref.kind}:{conversation_ref.id}",
            payload={"conversation_ref": conversation_ref, "message": payload},
            context={},
        )
        dispatch = getattr(self._runtime_events, "dispatch_envelope", None)
        if callable(dispatch):
            envelope = await dispatch(envelope)
        if envelope.consumed:
            return envelope.result
        send_payload = envelope.payload.get("message", payload)
        # 只有指定了通道才带 channel：单通道/旧适配器的 send 没有这个参数，
        # 传 None 会让它们 TypeError；None 本来就表示「交给适配器默认通道」。
        channel_kwargs: dict[str, Any] = {"channel": channel} if channel else {}
        if proactive:
            channel_kwargs["proactive"] = True
        # 不等 echo 回执：请求写上线即视为发送成功。等待回执会把 agent 循环
        # 卡在上游往返上，而实测发送几乎不会失败（失败由连接状态与心跳发现）。
        result = await asyncio.wait_for(
            self._adapter.send(conversation_ref, send_payload, wait_response=False, **channel_kwargs),
            timeout=self._io_timeout_seconds,
        )
        after = RuntimeEnvelope(
            kind="reply_lifecycle",
            stage="message.send.after",
            source="app.reply",
            target=f"{conversation_ref.kind}:{conversation_ref.id}",
            payload={"conversation_ref": conversation_ref, "message": send_payload, "result": result},
            context={},
        )
        if callable(dispatch):
            await dispatch(after)
        return result

    async def call_api_with_timeout(self, action: str, params: dict[str, Any]) -> Any:
        return await asyncio.wait_for(
            self._adapter.call_api(action, params),
            timeout=self._io_timeout_seconds,
        )

    # ── main send flow ─────────────────────────────────────────

    async def send_reply(
        self,
        event: Any,
        text: str,
        *,
        reply_to_message_id: int | None = None,
        mention_user_ids: list[int | str] | None = None,
        segments: list[str] | None = None,
        send_original: bool = False,
        images: list[int] | None = None,
        self_sent: SelfSentSink | None = None,
        sender_names: list[str] | None = None,
        split_preview: ReplySplitPreview | None = None,
        channel: str | None = None,
    ) -> bool:
        """发送一段回复；返回是否真的发出了内容。

        清洗后没有正文（含裸 cancel）且没有可用图片时返回 False，不发空消息。
        send_original 只跳过分句，不跳过安全清洗；图片不因附带文字被清空而丢弃。
        调用方（工具层）据此提示未发送，而不是误报「已发送」。

        channel 为空时跟随事件来自的通道（双待模式下每个事件自带 neobot_channel）；
        显式传值优先，用于「这条回复指定用另一个框架发」。
        """
        requested_channel = channel
        channel = channel or getattr(event, "neobot_channel", None) or None
        # 双待模式两个 bot 的 QQ 号不同：self-sent 历史优先记事件自己的账号
        bot_account = int(getattr(event, "bot_account", 0) or 0)
        before_postprocess = await self._debug_helper.emit_runtime_event(
            "reply.postprocess.before",
            event,
            text=text,
            segments=segments,
            send_original=send_original,
            images=images,
        )
        text = str(before_postprocess.payload.get("text", text))
        segments = before_postprocess.payload.get("segments", segments)
        send_original = bool(before_postprocess.payload.get("send_original", send_original))
        images = before_postprocess.payload.get("images", images)
        # 输出兜底清洗：不动 text/segments 之外的东西，且这里的 text 就是
        # self-sent 写回历史的文本（见下方 _emit_self_sent_text），因此正反馈
        # 的源头也在这里被切断（详见 reply/output_guard.py）。
        original_text_length = len(str(text or ""))
        text, segments = self._sanitize_outgoing(
            text,
            segments,
            sender_names=sender_names,
            prefer_text=send_original,
            split_preview=split_preview,
        )
        before_send = await self._debug_helper.emit_runtime_event(
            "reply.send.before",
            event,
            text=text,
            segments=segments,
            send_original=send_original,
            images=images,
            reply_to_message_id=reply_to_message_id,
            mention_user_ids=mention_user_ids,
        )
        if before_send.consumed:
            event.send_response = before_send.result
            try:
                event.transition(ReplyState.COMPLETED)
            except RuntimeError:
                pass
            return True
        text = str(before_send.payload.get("text", text))
        segments = before_send.payload.get("segments", segments)
        send_original = bool(before_send.payload.get("send_original", send_original))
        images = before_send.payload.get("images", images)
        reply_to_message_id = before_send.payload.get("reply_to_message_id", reply_to_message_id)
        mention_user_ids = before_send.payload.get("mention_user_ids", mention_user_ids)
        # 插件可能在 reply.send.before 里改写文本，清洗必须在改写之后再做一次，
        # 否则「最后一道兜底」会被插件绕过。清洗幂等，重复调用无副作用。
        text, segments = self._sanitize_outgoing(
            text,
            segments,
            sender_names=sender_names,
            prefer_text=send_original,
            split_preview=split_preview,
        )
        if not (str(text or "").strip() or segments or images):
            self._logger.warning(
                "回复清洗后为空，已丢弃发送",
                event="reply.send_empty",
                event_id=event.event_id,
                original_text_length=original_text_length,
                cleaned_text_length=len(str(text or "")),
                chat_flow_id=f"{event.conversation_ref.kind}:{event.conversation_ref.id}"
                if event.conversation_ref is not None
                else "",
            )
            self._leave_sending(event, event.conversation_ref.kind if event.conversation_ref else "")
            return False

        self._enter_sending(event)
        event.send_incomplete = True
        conv_ref = event.conversation_ref
        if conv_ref is None:
            raise ValueError("ReplyEvent.conversation_ref is None")
        if requested_channel is None and not self._event_is_addressed(event):
            # 普通/随机回复优先非官方；被 @ 时只由被 @ 的那个 bot 回复，不跨通道改投。
            conv_ref, channel = self._preferred_linked_group_target(conv_ref, channel)

        send_results: list[object] = []
        formatted_messages: list[list[dict]] = []

        def record_delivery(result: object) -> None:
            # 后续分句、图片索引或用量记录失败，也不能丢失已经发生的投递。
            send_results.append(result)
            event.send_response = send_results[0] if len(send_results) == 1 else send_results
            if self_sent is not None and self_sent.on_delivered is not None:
                self_sent.on_delivered()

        # Phase A: send images first (one by one)
        if images:
            image_entries = [
                (image_number, entry)
                for image_number in images
                if self._emoji_service is not None
                and (entry := self._emoji_service.get_entry(image_number)) is not None
            ]
            for index, (image_number, entry) in enumerate(image_entries):
                formatted_messages.append([prepare_image_segment(self._file_server, entry.file_path)])
                image_result = await send_image(
                    self._file_server,
                    self._adapter,
                    conv_ref,
                    entry.file_path,
                    wait_response=False,
                    channel=channel,
                    proactive=bool(event.proactive),
                )
                if not send_response_ok(image_result):
                    self._logger.info(
                        "图片消息发送失败",
                        event_id=event.event_id,
                        error=str(getattr(image_result, "message", "") or ""),
                    )
                    self._leave_sending(event, conv_ref.kind)
                    return False
                record_delivery(image_result)
                if index == len(image_entries) - 1 and not text.strip() and not segments:
                    event.send_incomplete = False
                # 历史里记成真实工具调用 send_reply(emoji_numbers=[n]) + 图片索引回执，
                # 管线重置后模型才知道「这张表情包已经发过了」，不会反复重发。
                await self._emit_self_sent_image(
                    self_sent,
                    conv_ref,
                    entry.file_path,
                    bot_account=bot_account,
                    tool_arguments={"emoji_numbers": [image_number]},
                    call_id=self_sent.call_id if self_sent is not None else "",
                )
                await self._emoji_service.record_usage(image_number)

        # Phase C: send text (segmented, with cooldown)
        # 已经发过图片、且清洗后没有任何文字可发时，直接收尾：
        # 不要为了「走完流程」再发一条空文本消息（审查实测：空 data.text 会真的上线）。
        if images and not str(text or "").strip() and not segments:
            if not send_results:
                if event.state is ReplyState.SENDING:
                    event.transition(ReplyState.GENERATING)
                return False
            event.send_response = send_results[0] if len(send_results) == 1 else send_results
            event.send_incomplete = False
            self._leave_sending(event, conv_ref.kind)
            self._debug_helper.record(
                "reply_sent",
                event,
                formatted=formatted_messages,
                reply_to_message_id=reply_to_message_id,
            )
            return True
        reply_messages = self._build_reply_messages(
            text,
            segments=segments,
            send_original=send_original,
        )
        # Snapshot before handing the mutable list to hooks. Unchanged automatic
        # splits came from checked whole text; do not reinterpret an isolated word
        # in e.g. "cancel 是什么意思" as a cancellation decision.
        automatic_splits = not segments and not send_original
        original_messages = list(reply_messages)
        after_postprocess = await self._debug_helper.emit_runtime_event(
            "reply.postprocess.after",
            event,
            text=text,
            reply_messages=reply_messages,
            segments=segments,
            send_original=send_original,
        )
        reply_messages = list(after_postprocess.payload.get("reply_messages", reply_messages))
        # 插件也能在 reply.postprocess.after 改写逐条内容，而这一步在清洗之后：
        # 再清一遍，保证「最后一道兜底」不被插件绕过（清洗幂等，重复调用无副作用）。
        trusted_split = isinstance(split_preview, ReplySplitPreview) and split_preview.matches(text, reply_messages)
        reply_messages = clean_segments(
            reply_messages,
            known_sender_names=self._sender_names(sender_names),
            suppress_control_tokens=not (trusted_split or (automatic_splits and reply_messages == original_messages)),
        )
        if not reply_messages and not send_results:
            self._logger.warning(
                "回复清洗后为空，已丢弃发送",
                event="reply.send_empty",
                event_id=event.event_id,
                chat_flow_id=f"{conv_ref.kind}:{conv_ref.id}",
                original_segment_count=len(original_messages),
                cleaned_segment_count=len(reply_messages),
            )
            if event.state is ReplyState.SENDING:
                event.transition(ReplyState.GENERATING)
            return False
        is_group = conv_ref.kind == "group"
        pipeline_key = f"{conv_ref.kind}:{conv_ref.id}"

        for index, message_text in enumerate(reply_messages):
            if index > 0:
                cooldown = self._sentence_cooldown if is_group else self._private_sentence_cooldown
                last_time = self._last_sentence_time.get(pipeline_key, 0.0)
                elapsed = monotonic_seconds() - last_time
                if elapsed < cooldown:
                    await asyncio.sleep(cooldown - elapsed)

            formatted = self.build_reply_segments(
                text=message_text,
                conversation_kind=conv_ref.kind,
                reply_to_message_id=reply_to_message_id if index == 0 else None,
                mention_user_ids=mention_user_ids if index == 0 else None,
                channel=channel,
            )
            formatted_messages.append(formatted)
            text_result = await self.send_with_timeout(
                conv_ref, formatted, channel=channel, proactive=bool(event.proactive)
            )
            if not send_response_ok(text_result):
                self._logger.info(
                    "回复消息发送失败",
                    event_id=event.event_id,
                    error=str(getattr(text_result, "message", "") or ""),
                )
                self._leave_sending(event, conv_ref.kind)
                return False
            record_delivery(text_result)
            # 逐条按「真正发到 QQ 的那句文本」入队：重建后模型知道自己分几句说了什么
            self._emit_self_sent_text(
                self_sent,
                conv_ref,
                message_text,
                bot_account=bot_account,
                call_id=self_sent.call_id if self_sent is not None else "",
            )
            self._last_sentence_time[pipeline_key] = monotonic_seconds()

        event.send_response = send_results[0] if len(send_results) == 1 else send_results
        event.send_incomplete = False
        self._leave_sending(event, conv_ref.kind)
        self._debug_helper.record(
            "reply_sent",
            event,
            formatted=formatted_messages[0] if len(formatted_messages) == 1 else formatted_messages,
            reply_to_message_id=reply_to_message_id,
        )
        await self._debug_helper.emit_runtime_event(
            "reply.send.after",
            event,
            reply_to_message_id=reply_to_message_id,
            formatted_messages=formatted_messages,
            send_results=send_results,
        )
        return True

    # ── self-sent message tracking ──────────────────────────────
    #
    # 统一入队通道：所有「真实发出去了」的发送类型都经 _emit_self_sent* 写回队列，
    # 不再由各工具 handler 手工补记（手工补记必然会漏，且拿不到真实发送结果）。

    def push_self_sent_message(
        self,
        queue: Any,
        queue_copy: Any,
        queue_key: str,
        conv_ref: ConversationRef,
        text: str,
    ) -> asyncio.Task[None] | None:
        """（兼容入口）把 Bot 自身的一段文本发言入队并异步落盘。

        新代码统一走 send_reply 的 self_sent 通道；此方法保留给既有调用方与测试。
        """
        return self._emit_self_sent(
            SelfSentSink(queue=queue, snapshot=queue_copy, queue_key=queue_key),
            conv_ref,
            text,
        )

    def record_self_sent_text(
        self,
        sink: SelfSentSink | None,
        conv_ref: ConversationRef,
        text: str,
        *,
        bot_account: int = 0,
        tool_name: str = "send_reply",
        tool_arguments: dict[str, Any] | None = None,
        call_id: str = "",
    ) -> asyncio.Task[None] | None:
        """把一段真实发出的文本入队并落盘（供工具 handler 复用统一通道）。

        tool_name/tool_arguments 描述这次发言对应的工具调用（如
        send_official_markdown、send_long_reply 的 caption），重置后历史才能
        还原成真实工具调用而不是一段裸文本。

        call_id 是本轮 Agno 的真实 tool_call id（缺省时取当前工具调用上下文）：
        重建历史里的 tool_call_id 必须与 session 里的那条一致，否则 `known_prefix`
        在第一条自身发言处失配，后面整段历史会被当成新消息重复投喂。回执里同时带
        「你通过 X（目标）发送了：内容」的注记，下一轮一眼就能读到。
        """
        tool_call = SelfSentToolCall(
            name=tool_name,
            arguments=dict(tool_arguments or {"text": text}),
            result={
                "ok": True,
                "sent": sent_action_note(
                    SentAction(
                        tool=tool_name,
                        action="",
                        target=_target_label(conv_ref),
                        text=text,
                    )
                ),
            },
            call_id=_resolve_call_id(call_id),
        )
        return self._emit_self_sent(sink, conv_ref, text, bot_account=bot_account, tool_call=tool_call)

    async def record_self_sent_image(
        self,
        sink: SelfSentSink | None,
        conv_ref: ConversationRef,
        file_path: Any,
        *,
        kind: str = "image",
        source_note: str = "",
        bot_account: int = 0,
        tool_name: str = "send_reply",
        tool_arguments: dict[str, Any] | None = None,
        call_id: str = "",
    ) -> asyncio.Task[None] | None:
        """把一张真实发出的图片按「索引」入队（产物进 temp 图库，队列只留引用）。

        索引里同时写 temp 图库 id（可被 image_context 再次取回查看）与 file: 路径
        （图库清理后仍能定位产物），不写图片内容 ⇒ 不占上下文窗口。

        同时记录这次发图对应的工具调用（send_reply 的 emoji_numbers / send_long_reply
        的图片参数）与回执里的图片索引：重置后的历史据此重建「发过哪张图」。
        """
        if sink is None or not sink.usable:
            return None
        index_text = await self._build_image_index_text(file_path, kind=kind, source_note=source_note)
        tool_call = SelfSentToolCall(
            name=tool_name,
            arguments=dict(tool_arguments or {"image_path": str(file_path)}),
            result={
                "ok": True,
                "image_index": index_text,
                "sent": sent_action_note(
                    SentAction(
                        tool=tool_name,
                        target=_target_label(conv_ref),
                        text=index_text,
                        artifacts=(index_text,),
                    )
                ),
            },
            call_id=_resolve_call_id(call_id),
        )
        return self._emit_self_sent(sink, conv_ref, index_text, bot_account=bot_account, tool_call=tool_call)

    async def record_self_sent_voice(
        self,
        sink: SelfSentSink | None,
        conv_ref: ConversationRef,
        text: str,
        *,
        file_hint: str = "",
        bot_account: int = 0,
        tool_name: str = "speak",
        tool_arguments: dict[str, Any] | None = None,
        call_id: str = "",
    ) -> asyncio.Task[None] | None:
        """把一条真实发出的语音入队：暂无解析能力 ⇒ 原始文本 + 音频文件索引。"""
        if sink is None or not sink.usable:
            return None
        hint = str(file_hint or "").strip()
        if hint and not hint.startswith("file:"):
            hint = f"file:{hint}"
        head = f"[语音:{hint}]" if hint else "[语音]"
        spoken = str(text or "").strip()
        tool_call = SelfSentToolCall(
            name=tool_name,
            arguments=dict(tool_arguments or {"text": spoken}),
            result={
                "ok": True,
                "file_index": head,
                "sent": sent_action_note(
                    SentAction(
                        tool=tool_name,
                        target=_target_label(conv_ref),
                        text=f"{head} {spoken}" if spoken else head,
                        artifacts=(head,),
                    )
                ),
            },
            call_id=_resolve_call_id(call_id),
        )
        return self._emit_self_sent(
            sink, conv_ref, f"{head} {spoken}" if spoken else head, bot_account=bot_account, tool_call=tool_call
        )

    def action_recorder(
        self, sink: SelfSentSink | None, *, bot_account: int = 0
    ) -> SentActionLog | None:
        """绑定该 sink 的外发记录宿主（统一记录入口；技能/动作类工具用）。

        与 `record_self_sent_*` 共用同一个入队通道（源队列 + 管线快照）与同一个
        落盘入口，因此「通过 onebot__call / poke_user / 群管理发出的东西」和
        `send_reply` 说的内容拥有同样的自见性。
        """
        if sink is None or not sink.usable:
            return None
        kind = str(sink.queue_key or "").split(":", 1)[0]
        return SentActionLog(
            queue=sink.queue,
            queue_key=sink.queue_key,
            kind=kind if kind in {"group", "private"} else "",
            snapshot=sink.snapshot,
            bot_name=self._bot_name,
            bot_account=self._resolve_bot_account(bot_account),
            persist=lambda conv, text, message_id, tool_call: self._schedule_self_sent_persist(
                conv, text, message_id, bot_account=bot_account, tool_call=tool_call
            ),
            logger=self._logger,
        )

    def record_sent_action(self, sink: SelfSentSink | None, action: SentAction) -> bool:
        """把一次外发动作写回会话历史（统一记录入口的 `ReplySender` 宿主）。"""
        recorder = self.action_recorder(sink, bot_account=action.bot_account)
        if recorder is None:
            return False
        return recorder.record_action(action)

    def _next_self_sent_message_id(self) -> int:
        """生成严格递减的负数合成消息 id（与后端真实 id 不同源，天然不撞号）。"""
        return next_self_sent_message_id()

    def _build_self_sent_message(
        self, conv_ref: ConversationRef, text: str, synthetic_msg_id: int, bot_account: int = 0
    ) -> Any:
        """把一段 Bot 自身发言构造为可入队的消息对象。"""
        return build_self_sent_message(
            conv_ref,
            text,
            synthetic_msg_id,
            bot_qq=self._resolve_bot_account(bot_account),
            bot_name=self._bot_name,
        )

    def _emit_self_sent(
        self,
        sink: SelfSentSink | None,
        conv_ref: ConversationRef,
        text: str,
        *,
        bot_account: int = 0,
        tool_call: SelfSentToolCall | None = None,
    ) -> asyncio.Task[None] | None:
        """唯一入队点：写回源队列 + 管线快照，并异步落盘一份（无独立历史上限）。

        tool_call 随队列条目一起保存：管线重置后 role_messages 能把它重建成
        assistant.tool_calls + tool 回执，而不是一段无法归因的文本。
        """
        if sink is None or not sink.usable or not str(text or "").strip():
            return None
        synthetic_msg_id = self._next_self_sent_message_id()
        try:
            message = self._build_self_sent_message(conv_ref, text, synthetic_msg_id, bot_account=bot_account)
            sink.queue.push(sink.queue_key, message, tool_call=tool_call)
            if sink.snapshot is not None and sink.snapshot is not sink.queue:
                sink.snapshot.push(sink.queue_key, message, tool_call=tool_call)
        except Exception as exc:
            # 入队失败绝不能反噬发送路径：宁可少一条上下文，也不能让回复发不出去。
            self._logger.warning(
                "已发送消息未写入会话上下文",
                event="reply.history_queue_failed",
                chat_flow_id=f"{conv_ref.kind}:{conv_ref.id}",
                message_id=synthetic_msg_id,
                error_type=type(exc).__name__,
                error=str(exc),
            )
            return None
        # 本次工具调用已经写过属于自己的发言记录：工具执行层据此跳过 compact 补记
        # （替代过去按工具名硬编码的发送白名单）。
        mark_sent_action_recorded()
        return self._schedule_self_sent_persist(
            conv_ref, text, synthetic_msg_id, bot_account=bot_account, tool_call=tool_call
        )

    def _emit_self_sent_text(
        self,
        sink: SelfSentSink | None,
        conv_ref: ConversationRef,
        text: str,
        *,
        bot_account: int = 0,
        tool_name: str = "send_reply",
        tool_arguments: dict[str, Any] | None = None,
        call_id: str = "",
    ) -> asyncio.Task[None] | None:
        return self.record_self_sent_text(
            sink,
            conv_ref,
            text,
            bot_account=bot_account,
            tool_name=tool_name,
            tool_arguments=tool_arguments,
            call_id=call_id,
        )

    async def _emit_self_sent_image(
        self,
        sink: SelfSentSink | None,
        conv_ref: ConversationRef,
        file_path: Any,
        *,
        kind: str = "image",
        source_note: str = "",
        bot_account: int = 0,
        tool_name: str = "send_reply",
        tool_arguments: dict[str, Any] | None = None,
        call_id: str = "",
    ) -> asyncio.Task[None] | None:
        return await self.record_self_sent_image(
            sink,
            conv_ref,
            file_path,
            kind=kind,
            source_note=source_note,
            bot_account=bot_account,
            tool_name=tool_name,
            tool_arguments=tool_arguments,
            call_id=call_id,
        )

    async def _build_image_index_text(self, file_path: Any, *, kind: str, source_note: str) -> str:
        label = "Markdown图片" if kind == "markdown" else "图片"
        path = Path(str(file_path))
        image_id = await self._register_temp_image(path)
        ref = f"{image_id} file:{path}" if image_id else f"file:{path}"
        text = f"[{label}:{ref}]"
        note = " ".join(str(source_note or "").split())
        if kind == "markdown" and note:
            text = f"{text} {note[:_MARKDOWN_INDEX_SOURCE_CHARS]}"
        return text

    async def _register_temp_image(self, file_path: Path) -> str | None:
        """把本地图片登记进 temp 图库（TMP_SOURCE → tmp_xxx）。

        失败时返回 None，调用方退化为 file: 索引；绝不影响发送路径。
        """
        registrar = self._image_registrar
        if registrar is None:
            return None
        try:
            if not file_path.is_file():
                return None
            result = registrar(file_path)
            if inspect.isawaitable(result):
                result = await result
        except Exception as exc:
            self._logger.warning("Bot 自发图片登记 temp 图库失败（已降级为 file: 索引）", error=str(exc))
            return None
        image_id = getattr(result, "image_id", None)
        if image_id is None and isinstance(result, str):
            image_id = result
        return str(image_id) if image_id else None

    def _resolve_bot_account(self, bot_account: int = 0) -> int:
        """机器人 QQ 号统一从提供者取：调用方不再关心事件/通道/config。"""
        return int(bot_account) if bot_account else primary_bot_account(self._config)

    def _schedule_self_sent_persist(
        self,
        conv_ref: ConversationRef,
        text: str,
        synthetic_msg_id: int,
        *,
        bot_account: int = 0,
        tool_call: SelfSentToolCall | None = None,
    ) -> asyncio.Task[None] | None:
        """把落盘调度成后台任务：发送路径绝不等数据库。"""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None
        task = loop.create_task(
            self.persist_self_sent_message(
                conv_ref,
                text,
                synthetic_msg_id=synthetic_msg_id,
                bot_account=bot_account,
                tool_call=tool_call,
            )
        )
        self._self_sent_persist_tasks.add(task)
        task.add_done_callback(self._self_sent_persist_tasks.discard)
        return task

    async def persist_self_sent_message(
        self,
        conv_ref: ConversationRef,
        text: str,
        *,
        synthetic_msg_id: int | None = None,
        occurred_at: datetime | None = None,
        bot_account: int = 0,
        tool_call: SelfSentToolCall | None = None,
    ) -> None:
        """把 Bot 自己发出的消息写入 MessageData（软重启后据此补齐 assistant 块）。

        复用既有 MessageData 表与仓库，不新建表；event_id 形如 self:<合成消息id>，
        与后端真实 message_id 不冲突。tool_call 随消息一起落库（发送工具 full 显示
        所需的参数/产物索引），供恢复时重建 assistant.tool_calls。
        本方法永不抛异常：任何失败（无 UoW、无表、写冲突）都只记日志，绝不能反噬发送路径。
        """
        if not text or not text.strip():
            return
        try:
            factory = self._self_sent_uow_factory or _default_self_sent_uow_factory()
            if factory is None:
                return
            message_id = synthetic_msg_id if synthetic_msg_id is not None else -int(time.time() * 1_000_000)
            async with factory() as uow:
                await uow.messages.save_message(
                    IncomingMessage(
                        event_id=self_sent_event_id(message_id),
                        conversation=conv_ref,
                        sender_id=str(self._resolve_bot_account(bot_account)),
                        sender_name=self._bot_name,
                        text=text,
                        occurred_at=occurred_at or now_utc(),
                        tool_call=tool_call_payload(tool_call),
                    )
                )
                await uow.commit()
        except Exception as exc:
            self._logger.warning(
                "已发送消息未写入历史记录",
                event="reply.history_persist_failed",
                chat_flow_id=f"{conv_ref.kind}:{conv_ref.id}",
                message_id=synthetic_msg_id,
                error_type=type(exc).__name__,
                error=_redacted_error_text(exc),
            )

    def schedule_persist_tool_call(
        self,
        conv_ref: ConversationRef,
        tool_call: SelfSentToolCall,
        *,
        occurred_at: datetime | None = None,
        bot_account: int = 0,
    ) -> asyncio.Task[None] | None:
        """把非发送工具的落盘调度成后台任务：工具执行路径绝不等数据库。"""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None
        task = loop.create_task(
            self.persist_tool_call(conv_ref, tool_call, occurred_at=occurred_at, bot_account=bot_account)
        )
        self._self_sent_persist_tasks.add(task)
        task.add_done_callback(self._self_sent_persist_tasks.discard)
        return task

    async def persist_tool_call(
        self,
        conv_ref: ConversationRef,
        tool_call: SelfSentToolCall,
        *,
        occurred_at: datetime | None = None,
        bot_account: int = 0,
    ) -> None:
        """把一次非发送工具调用写入 MessageData（text="" + tool_call 完整元数据）。

        与 self-sent 消息复用同一张表与既有仓库；event_id 形如 tool:<call_id>，
        不与 self:<合成消息id> / 真实 message_id 冲突。本方法永不抛异常：任何失败
        都只记日志，绝不能反噬工具执行路径。
        """
        payload = tool_call_payload(tool_call)
        if payload is None:
            return
        try:
            factory = self._self_sent_uow_factory or _default_self_sent_uow_factory()
            if factory is None:
                return
            call_id = str(tool_call.call_id or "").strip()
            event_id = f"tool:{call_id or int(time.time() * 1_000_000)}:{uuid.uuid4().hex}"
            async with factory() as uow:
                await uow.messages.save_message(
                    IncomingMessage(
                        event_id=event_id,
                        conversation=conv_ref,
                        sender_id=str(self._resolve_bot_account(bot_account)),
                        sender_name=self._bot_name,
                        text="",
                        occurred_at=occurred_at or now_utc(),
                        tool_call=payload,
                    )
                )
                await uow.commit()
        except Exception as exc:
            self._logger.warning(
                "工具调用未写入历史记录",
                event="tool.history_persist_failed",
                chat_flow_id=f"{conv_ref.kind}:{conv_ref.id}",
                tool_name=tool_call.name,
                call_id=tool_call.call_id,
                error_type=type(exc).__name__,
                error=_redacted_error_text(exc),
            )

    # ── message building ────────────────────────────────────────

    @staticmethod
    def build_reply_segments(
        *,
        text: str,
        conversation_kind: str,
        reply_to_message_id: int | None = None,
        mention_user_ids: list[int | str] | None = None,
        channel: str | None = None,
    ) -> list[dict]:
        segments: list[dict] = []
        if mention_user_ids and conversation_kind == "group":
            from neobot_app.bot_accounts import looks_like_real_qq
            from neobot_app.user_identity import openid_for_qq

            text = _LEADING_MENTION_TEXT.sub("", text, count=1)
            for raw in mention_user_ids:
                # mention 参数可能是真实 QQ 数字或官方 openid 字符串：原样按字符串处理
                target = str(raw or "").strip()
                if not target:
                    continue
                if channel == "official" and looks_like_real_qq(target):
                    # 官方 @ 需要 openid：真实 QQ 号只能通过人工绑定反查
                    mapped = openid_for_qq(target, channel)
                    if mapped:
                        target = mapped
                segments.append(
                    {
                        "type": "at",
                        "data": {"qq": target},
                    }
                )

        if reply_to_message_id is not None:
            segments.append({"type": "reply", "data": {"id": str(reply_to_message_id)}})

        segments.append({"type": "text", "data": {"text": text}})
        return segments

    # ── internals ───────────────────────────────────────────────

    def _sanitize_outgoing(
        self,
        text: str,
        segments: list[str] | None,
        *,
        sender_names: list[str] | None = None,
        prefer_text: bool = False,
        split_preview: ReplySplitPreview | None = None,
    ) -> tuple[str, list[str] | None]:
        """发送前的统一清洗入口（text 与 segments 两条路径共用同一套规则）。

        `segments` 路径此前完全跳过清洗（只有 text 路径跑 process_reply_text），
        这里把「前缀标注 / <think> 标签」的清洗补齐到两条路径上：同一个模型输出
        不该因为走哪条路径而有不同的清洗结果。

        text 与 segments 都清洗后为空时，text 退化为空串 —— 由调用方跳过发送，
        绝不把一段空消息当作「已回复」发出去。
        """
        names = self._sender_names(sender_names)
        # text 与 segments 一律都清洗：segments 存活时 text 也不能放过 ——
        # send_original=true 会让 _build_reply_messages 选中 text，脏 text 会直通线上。
        cleaned_text = self._clean_text_only(text, names)
        if segments:
            trusted_split = isinstance(split_preview, ReplySplitPreview) and split_preview.matches(text, segments)
            kept = clean_segments(
                segments,
                known_sender_names=names,
                suppress_control_tokens=not trusted_split,
            )
            if kept:
                return cleaned_text, kept
            # Explicit segments are the selected body. If they are all rejected,
            # do not send the ignored text placeholder/draft as a fallback.
            return (cleaned_text if prefer_text else ""), None
        return cleaned_text, segments

    @staticmethod
    def _clean_text_only(text: str, sender_names: list[str]) -> str:
        original = str(text or "")
        cleaned = clean_text(original, known_sender_names=sender_names)
        if should_drop(original, cleaned, known_sender_names=sender_names):
            return ""
        return cleaned

    def _sender_names(self, extra: list[str] | None) -> list[str]:
        """收集「我自己可能长什么样」的名字集合（配置昵称 + 队列里用过的显示名）。"""
        names: list[str] = []
        seen: set[str] = set()
        for value in [self._bot_name, *list(extra or [])]:
            name = str(value or "").strip()
            if name and name not in seen:
                seen.add(name)
                names.append(name)
        return names

    def _build_reply_messages(
        self,
        text: str,
        *,
        segments: list[str] | None = None,
        send_original: bool = False,
    ) -> list[str]:
        if send_original:
            # text 被清洗成空时不要返回 [""]（那会发出一条空消息），
            # 退回 segments / 交由调用方判空跳过（见 send_reply 的空判）。
            stripped = text.strip()
            if stripped:
                return [stripped]
            if segments:
                return [s.strip() for s in segments if s.strip()]
            return []
        if segments:
            cleaned = [s.strip() for s in segments if s.strip()]
            if cleaned:
                return cleaned
        result = process_reply_text(
            text,
            bot_name=self._bot_name,
            fallback_template=self._long_reply_fallback_template,
            max_length=self._long_reply_max_length,
            max_sentence_count=self._long_reply_max_sentence_count,
        )
        return result.messages

    def _can_use_markdown_image(self, text: str) -> bool:
        if self._markdown_image_converter is None:
            return False
        result = process_reply_text(
            text,
            bot_name=self._bot_name,
            fallback_template=self._long_reply_fallback_template,
            max_length=self._long_reply_max_length,
            max_sentence_count=self._long_reply_max_sentence_count,
        )
        return result.fallback_used

    async def _render_long_reply_as_image(self, text: str) -> Path:
        return await self._markdown_image_converter.convert(text)
