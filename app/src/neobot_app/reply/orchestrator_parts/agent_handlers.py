"""agent 工具回调：把模型工具调用转成真实回复动作。

除了「把内容发出去」，这里还负责**让下一轮看得见自己发过什么**：每个真实
外发动作（文字/图片/语音/官方卡片/戳一戳/表情回应/官方群管理）都会带真实
`call_id` 写回会话历史（`SentAction` / `record_self_sent_*`），重建出来的
assistant.tool_calls 与 tool 回执里既有真实参数，也有「你通过 X（目标）发送了：Y」
的注记 —— 模型不会因为「不知道自己已经做过」而重复发送。
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any, TYPE_CHECKING

from neobot_app.bot_accounts import bot_account_for_event
from neobot_app.message.history_recorder import SentAction, record_sent_action
from neobot_app.reply.event import ReplyState
from neobot_app.reply.postprocess import ReplySplitPreview
from neobot_app.reply.sender import send_response_ok
from neobot_app.utils.media_sender import send_image
from ._runtime import asyncio
from .agent_state import AgentLoopState
from .sending import _segment_file_hint

if TYPE_CHECKING:
    from neobot_app.message.numbering import MessageNumbering
    from neobot_app.message.queue import MessageQueue
    from neobot_app.reply.event import ReplyEvent


_MAX_VISIBLE_PARAM_CHARS = 200


def _visible_params(params: Any) -> dict[str, Any]:
    """脱敏 + 限长的可见参数：重建 assistant.tool_calls 时回放的那一份。"""
    from neobot_app.observability.log_records import redact_sensitive

    if not isinstance(params, dict):
        return {}
    visible: dict[str, Any] = {}
    for key, value in params.items():
        if isinstance(value, str):
            visible[str(key)] = redact_sensitive(value)[:_MAX_VISIBLE_PARAM_CHARS]
        elif isinstance(value, (int, float, bool)) or value is None:
            visible[str(key)] = value
        else:
            visible[str(key)] = redact_sensitive(str(value))[:_MAX_VISIBLE_PARAM_CHARS]
    return visible


class AgentHandlersMixin:

    # ── 统一外发记录（自见性） ──────────────────────────────────

    def _record_sent_action(
        self,
        action: SentAction,
        *,
        queue: Any = None,
        queue_copy: Any = None,
        queue_key: str = "",
        event: Any = None,
    ) -> bool:
        """把一次真实外发动作写回会话历史（统一记录入口）。

        有本会话 sink 时用 `ReplySender.action_recorder`（源队列 + 管线快照，
        与 `send_reply` 同一条入队通道）；否则退回当前工具调用上下文里的记录器。
        永不抛异常：写历史失败绝不能反噬发送路径。
        """
        recorder = None
        if queue is not None and queue_key:
            factory = getattr(getattr(self, "_sender", None), "action_recorder", None)
            if callable(factory):
                recorder = factory(
                    self._self_sent_sink(queue, queue_copy, queue_key),
                    bot_account=(
                        bot_account_for_event(event, self._config)
                        if event is not None
                        else 0
                    ),
                )
        return record_sent_action(action, recorder=recorder)

    async def _agent_react_emoji_handler(
        self,
        queue: MessageQueue,
        queue_copy: MessageQueue,
        queue_key: str,
        numbering: MessageNumbering,
        message_number: int,
        emoji_id: int,
        tool_call_id: str = "",
    ) -> str:
        from neobot_adapter.request.message import set_msg_emoji_like

        msg_id = numbering.get_message_id(message_number)
        if msg_id is None:
            return f"错误：消息编号 {message_number} 不存在于当前上下文中"

        await asyncio.wait_for(
            set_msg_emoji_like(message_id=msg_id, emoji_id=emoji_id),
            timeout=self._get_io_timeout_seconds(),
        )

        from neobot_app.emoji.mapping import lookup_emoji

        emoji_info = lookup_emoji(emoji_id)
        emoji_label = emoji_info[0] if emoji_info else f"#{emoji_id}"
        # 归属必须是「我做了」：以前写 ReactionEntry，重建后被渲染成 user 块
        # （「有人对 N 号消息做了表情回应」），模型既认不出是自己做的，也会重复点。
        self._record_sent_action(
            SentAction(
                tool="react_emoji",
                action="set_msg_emoji_like",
                conversation=self._conversation_from_key(queue_key),
                target=f"消息 {message_number}",
                text=f"对 {message_number} 号消息做出表情回应：{emoji_label}",
                arguments={"message_number": message_number, "qq_emoji_id": emoji_id},
                call_id=str(tool_call_id or ""),
                origin="reply_tool:react_emoji",
            ),
            queue=queue,
            queue_copy=queue_copy,
            queue_key=queue_key,
        )
        return f"已对消息{message_number}做出表情回应:{emoji_label}"

    @staticmethod
    def _conversation_from_key(queue_key: str) -> Any:
        """`group:123` / `123` → ConversationRef（缺 kind 时按群聊处理）。"""
        from neobot_contracts.models import ConversationRef

        raw = str(queue_key or "").strip()
        if ":" in raw:
            kind, _, ident = raw.partition(":")
        else:
            kind, ident = "group", raw
        if kind in {"private", "friend"}:
            kind = "private"
        elif kind != "group":
            kind = "group"
        return ConversationRef(kind=kind, id=ident) if ident else None

    async def _agent_cancel_handler(
        self, state: AgentLoopState, event: ReplyEvent, reason: str | None = None
    ) -> None:
        state.cancelled = True
        self._clear_unsent_marker(event)
        event.error = reason or "agent 主动取消回复"
        if not event.is_terminal:
            event.transition(ReplyState.CANCELLED)
        self._logger.debug(
            "Agent主动取消回复",
            event_id=event.event_id,
            reason=reason,
        )

    async def _agent_send_reply_handler(
        self,
        state: AgentLoopState,
        event: ReplyEvent,
        queue: MessageQueue,
        queue_copy: MessageQueue,
        queue_key: str,
        numbering: MessageNumbering,
        text: str,
        reply_to: int | None = None,
        mention: list[int | str] | None = None,
        segments: list[str] | None = None,
        send_original: bool = False,
        images: list[int] | None = None,
        split_preview: ReplySplitPreview | None = None,
        channel: str | None = None,
        tool_call_id: str = "",
    ) -> bool:
        """发送回复；返回是否真的发出了内容（False ⇒ 工具层提示模型重新生成）。

        只有真的发出去了才把 round 标记为「已回复」：清洗后为空时不标记，
        这样主循环不会在模型还没说出正文时就退出（否则整轮静默结束）。

        tool_call_id 是本轮 Agno 的真实 tool_call id，随 self-sent 记录写进队列：
        重建历史的 `tool_call_id` 与会话一致，`known_prefix` 才不会失配。
        """
        event.generated_text = text
        before_message_id = queue.get_last_message_id(queue_key)
        sink = self._self_sent_sink(queue, queue_copy, queue_key)
        if tool_call_id:
            sink = replace(sink, call_id=str(tool_call_id))
        # 发送前清洗只使用当前会话的发送者标签（含快照中的历史标签）。
        sender_names = self._known_sender_names(queue, queue_copy, queue_key=queue_key)
        if reply_to is not None:
            event.reply_to_number = reply_to
            msg_id = numbering.get_message_id(reply_to)
            delivered = await self._send_reply(
                event,
                text,
                reply_to_message_id=msg_id,
                mention_user_ids=mention,
                segments=segments,
                send_original=send_original,
                images=images,
                self_sent=sink,
                sender_names=sender_names,
                **({"split_preview": split_preview} if split_preview is not None else {}),
                **({"channel": channel} if channel else {}),
            )
        else:
            delivered = await self._send_reply(
                event,
                text,
                mention_user_ids=mention,
                segments=segments,
                send_original=send_original,
                images=images,
                self_sent=sink,
                sender_names=sender_names,
                **({"split_preview": split_preview} if split_preview is not None else {}),
                **({"channel": channel} if channel else {}),
            )
        if delivered is not False:
            state.reply_sent = True
            self._clear_unsent_marker(event)
            self._record_reply_delivered(
                event, queue, queue_key, before_message_id=before_message_id
            )
        return delivered

    async def _agent_wait_handler(
        self,
        state: AgentLoopState,
        queue: MessageQueue,
        queue_copy: MessageQueue,
        queue_key: str,
        numbering: MessageNumbering,
        seconds: int = 20,
    ) -> str:
        max_wait = self._get_max_wait_seconds()
        wait_time = max(1, min(seconds, max_wait))
        await asyncio.sleep(wait_time)
        # 对比基准必须在收集前取：_collect_new_entries 会把新条目灌进快照，
        # 收集后再取会让重名提示的「新发送者」恒出现在 previous 里而不触发
        entries_before_wait = queue_copy.entries(queue_key)
        new_entries = self._collect_new_entries(queue, queue_copy, queue_key)
        if new_entries:
            # 睡眠拦截:睡眠中被@则唤醒并注入唤醒提示词,其余消息忽略
            if self._sleeping():
                if self._entries_have_at_mention(new_entries, queue_key=queue_key):
                    wake_prompt = self._wake_from_sleep() or ""
                    self._logger.info(
                        "睡眠中 wait 工具被@唤醒",
                        queue_key=queue_key,
                    )
                    return (
                        f"等待了 {wait_time} 秒,期间被@叫醒了。"
                        f"{wake_prompt}"
                    )
                self._logger.info(
                    "睡眠中 wait 工具忽略新消息",
                    queue_key=queue_key,
                    count=len(new_entries),
                )
                return (
                    f"等待了 {wait_time} 秒,期间收到新消息,"
                    "但 Bot 正在睡觉,暂不处理。"
                )
            new_text = numbering.apply_new(
                new_entries,
                queue_copy,
                context_entries=queue_copy.entries(queue_key),
                previous_entries=entries_before_wait,
            )
            # 刷新对比基准，下次 wait 的重名提示不基于过期快照
            state.previous_entries = queue_copy.entries(queue_key)
            if new_text:
                if state.is_group:
                    member_block = await self._render_new_member_block(
                        new_entries, state.rendered_user_ids
                    )
                    if member_block:
                        new_text += f"\n\n{member_block}"
                return (
                    f"等待了 {wait_time} 秒，期间收到新消息：\n{new_text}"
                )
        return f"等待了 {wait_time} 秒，期间没有收到新消息。"

    def _agent_search_emoji_handler(self, keyword: str) -> str:
        from neobot_app.emoji.mapping import search_emoji

        results = search_emoji(keyword)
        if not results:
            return f"未找到与「{keyword}」相关的QQ表情"
        lines = [f"搜索「{keyword}」的结果："]
        for item in results:
            lines.append(f"  ID {item['id']}: {item['name']} ({item['hint']})")
        return "\n".join(lines)

    async def _agent_send_official_markdown_handler(
        self,
        state: AgentLoopState,
        event: ReplyEvent,
        queue: MessageQueue,
        queue_copy: MessageQueue,
        queue_key: str,
        numbering: MessageNumbering,
        *,
        content: str,
        reply_to_number: int | None = None,
        at_everyone: bool = False,
        commands: list[dict] | None = None,
        display_text: str | None = None,
        tool_arguments: dict[str, Any] | None = None,
        tool_call_id: str = "",
    ) -> object:
        from neobot_app.reply.sender import send_response_ok

        conv_ref = event.conversation_ref
        if conv_ref is None:
            return {"status": "failed", "message": "会话不存在"}
        reply_id = numbering.get_message_id(reply_to_number) if reply_to_number is not None else None
        before_message_id = queue.get_last_message_id(queue_key)
        delivered = await self._sender.send_official_markdown(
            event,
            content,
            reply_to_message_id=reply_id,
            at_everyone=at_everyone,
            commands=commands or [],
            # 后台/定时任务触发的官方卡片没有被动窗口：透传主动消息标志。
            proactive=bool(event.proactive),
        )
        if not send_response_ok(delivered):
            self._logger.info(
                "官方 Markdown 消息发送失败",
                event_id=event.event_id,
                error=str(getattr(delivered, "message", "") or ""),
            )
            return delivered
        state.reply_sent = True
        self._clear_unsent_marker(event)
        event.send_response = delivered
        self._record_reply_delivered(
            event, queue, queue_key, before_message_id=before_message_id
        )
        await self._sender.record_self_sent_text(
            self._self_sent_sink(queue, queue_copy, queue_key),
            conv_ref,
            display_text or content,
            bot_account=bot_account_for_event(event, self._config),
            tool_name="send_official_markdown",
            tool_arguments=tool_arguments or {"content": content},
            call_id=tool_call_id,
        )
        return delivered

    async def _agent_official_group_manage_handler(
        self,
        *,
        action: str,
        params: dict[str, object],
        tool_call_id: str = "",
    ) -> dict:
        mapping = {
            "robot_status": "get_group_robot_status",
            "ban": "set_group_ban",
            "unban": "set_group_ban",
            "kick": "set_group_kick",
            "approve_join": "set_group_add_request",
            "reject_join": "set_group_add_request",
        }
        api_action = mapping[action]
        result = await self._call_api_with_timeout(api_action, dict(params))
        if not isinstance(result, dict):
            return {"status": "failed", "message": "官方群管理没有返回结果"}
        if str(result.get("status") or "").lower() != "failed":
            # 官方群管理是有社会后果的动作：目标（禁言谁/踢谁）必须留在历史里，
            # 否则下一轮它会以为自己还没处理完而重复操作（第二次必然报错）。
            self._record_sent_action(
                SentAction(
                    tool="official_group_manage",
                    action=action,
                    target=self._api_target_label(params),
                    text=f"{action} {self._api_target_label(params)}".strip(),
                    arguments={"action": action, **_visible_params(params)},
                    call_id=str(tool_call_id or ""),
                    origin="reply_tool:official_group_manage",
                )
            )
        return result

    @staticmethod
    def _api_target_label(params: dict[str, object]) -> str:
        """从动作参数里拼出「群 X · 用户 Y」形态的目标标签。"""
        parts: list[str] = []
        group_id = str(params.get("group_id") or "").strip()
        user_id = str(params.get("user_id") or "").strip()
        openid = str(params.get("openid") or params.get("group_openid") or "").strip()
        if group_id:
            parts.append(f"群 {group_id}")
        elif openid:
            parts.append(f"会话 {openid}")
        if user_id:
            parts.append(f"用户 {user_id}")
        return " · ".join(parts)

    async def _agent_speak_handler(
        self,
        state: AgentLoopState,
        event: ReplyEvent,
        queue: MessageQueue,
        queue_copy: MessageQueue,
        queue_key: str,
        text: str,
        tool_call_id: str = "",
    ) -> str:
        if self._tts_service is None:
            return "错误：TTS 服务未配置"
        segment = await asyncio.wait_for(
            self._tts_service.synthesize_segment(text),
            timeout=self._get_io_timeout_seconds(),
        )
        speak_conv = event.conversation_ref
        before_message_id = queue.get_last_message_id(queue_key)
        delivered = await self._send_with_timeout(
            speak_conv, [segment], proactive=bool(event.proactive)
        )
        from neobot_app.reply.sender import send_response_ok

        if not send_response_ok(delivered):
            self._logger.info(
                "语音消息发送失败",
                event_id=event.event_id,
                error=str(getattr(delivered, "message", "") or ""),
            )
            return "错误：语音发送失败，请检查后台日志或告知用户无法发送"
        # 与 send_reply 同语义：语音真实发出才视为已回复
        if delivered is not False:
            state.reply_sent = True
            self._clear_unsent_marker(event)
            event.send_response = delivered
            self._record_reply_delivered(
                event, queue, queue_key, before_message_id=before_message_id
            )
        # 语音入队：保留发送时的原始文本 + 音频文件索引
        # （暂无语音解析能力，文本原样留着；文件索引供将来取用）
        if speak_conv is not None:
            await self._sender.record_self_sent_voice(
                self._self_sent_sink(queue, queue_copy, queue_key),
                speak_conv,
                text,
                file_hint=_segment_file_hint(segment),
                bot_account=bot_account_for_event(event, self._config),
                call_id=tool_call_id,
            )
        return f"已发送语音消息，内容：{text[:50]}{'...' if len(text) > 50 else ''}"

    async def _agent_poke_user_handler(
        self,
        conv_kind: str,
        conv_id: str,
        user_id: int,
        tool_call_id: str = "",
    ) -> str:
        if conv_kind == "group":
            result = await self._call_api_with_timeout(
                "group_poke",
                {
                    "group_id": str(conv_id),
                    "user_id": user_id,
                },
            )
            if not self._api_succeeded(result):
                return f"群戳一戳失败: {result}"
            self._record_sent_action(
                SentAction(
                    tool="poke_user",
                    action="group_poke",
                    conversation=self._conversation_from_key(f"group:{conv_id}"),
                    target=f"群 {conv_id} · 用户 QQ {user_id}",
                    text=f"在群 {conv_id} 戳了戳 QQ {user_id}",
                    arguments={"conv_kind": conv_kind, "conv_id": conv_id, "user_id": user_id},
                    call_id=str(tool_call_id or ""),
                    origin="reply_tool:poke_user",
                )
            )
            return f"已在群{conv_id}中戳一戳 QQ:{user_id}"
        else:
            result = await self._call_api_with_timeout(
                "friend_poke",
                {
                    "user_id": user_id,
                },
            )
            if not self._api_succeeded(result):
                return f"好友戳一戳失败: {result}"
            self._record_sent_action(
                SentAction(
                    tool="poke_user",
                    action="friend_poke",
                    conversation=self._conversation_from_key(f"private:{conv_id}"),
                    target=f"私聊 {conv_id} · 用户 QQ {user_id}",
                    text=f"戳了戳好友 QQ {user_id}",
                    arguments={"conv_kind": conv_kind, "conv_id": conv_id, "user_id": user_id},
                    call_id=str(tool_call_id or ""),
                    origin="reply_tool:poke_user",
                )
            )
            return f"已戳一戳好友 QQ:{user_id}"

    async def _agent_send_long_reply_handler(
        self,
        state: AgentLoopState,
        event: ReplyEvent,
        queue: MessageQueue,
        queue_copy: MessageQueue,
        queue_key: str,
        numbering: MessageNumbering,
        image_path: str,
        caption: str = "",
        reply_to: int | None = None,
        mention: list[int | str] | None = None,
        markdown: str = "",
        channel: str | None = None,
        tool_call_id: str = "",
    ) -> None:
        conv_ref = event.conversation_ref
        # 未显式指定时跟随事件通道；双待下图片/说明文字与文本走同一个框架。
        channel = channel or getattr(event, "neobot_channel", None) or None
        before_message_id = queue.get_last_message_id(queue_key)
        # 解析消息编号 -> 实际 message_id
        reply_to_message_id = None
        if reply_to is not None:
            reply_to_message_id = numbering.get_message_id(reply_to)
        long_reply_sink = self._self_sent_sink(queue, queue_copy, queue_key) if conv_ref is not None else None
        # 发送说明文字（如果有）
        event.send_incomplete = True
        caption_delivered = False
        if caption.strip():
            caption_segs = self._build_reply_segments(
                text=caption.strip(),
                conversation_kind=conv_ref.kind if conv_ref else "",
                reply_to_message_id=reply_to_message_id,
                mention_user_ids=mention,
                channel=channel,
            )
            caption_delivered = await self._send_with_timeout(
                conv_ref, caption_segs, channel=channel, proactive=bool(event.proactive)
            )
            if conv_ref is not None and send_response_ok(caption_delivered):
                state.reply_sent = True
                self._clear_unsent_marker(event)
                event.send_response = caption_delivered
                self._record_reply_delivered(event, queue, queue_key, before_message_id=before_message_id)
                self._sender.record_self_sent_text(
                    long_reply_sink,
                    conv_ref,
                    caption.strip(),
                    bot_account=bot_account_for_event(event, self._config),
                    tool_name="send_long_reply",
                    tool_arguments={"caption": caption.strip()},
                    call_id=tool_call_id,
                )
        # 发送图片（不附带引用，图片单独发送）
        image_delivered = await send_image(
            self._file_server,
            self._adapter,
            conv_ref,
            Path(image_path),
            wait_response=False,
            channel=channel,
            proactive=bool(event.proactive),
        )
        if send_response_ok(image_delivered):
            state.reply_sent = True
            self._clear_unsent_marker(event)
            event.send_response = image_delivered
            event.send_incomplete = False
            self._record_reply_delivered(event, queue, queue_key, before_message_id=before_message_id)
        # 图片入队为「索引」：产物登记进 temp 图库（tmp_xxx）+ file 路径兜底，
        # Markdown 原文只留前 N 字来源标注（全文不再重复注入上下文）。
        # 只有真正发出去了才写历史：失败时写回索引会让重建后的历史谎报「已发送」。
        if conv_ref is not None and send_response_ok(image_delivered):
            await self._sender.record_self_sent_image(
                long_reply_sink,
                conv_ref,
                Path(image_path),
                kind="markdown",
                source_note=markdown,
                bot_account=bot_account_for_event(event, self._config),
                tool_name="send_long_reply",
                tool_arguments={"image_path": str(image_path)},
                call_id=tool_call_id,
            )
        if send_response_ok(image_delivered) or send_response_ok(caption_delivered):
            state.reply_sent = True
            self._clear_unsent_marker(event)
            event.send_response = (
                image_delivered if send_response_ok(image_delivered) else caption_delivered
            )
            self._record_reply_delivered(
                event, queue, queue_key, before_message_id=before_message_id
            )
        return image_delivered if send_response_ok(image_delivered) else caption_delivered
