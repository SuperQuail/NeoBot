"""命令服务:消息进入 → 触发判断 → 解析 → 权限 → 执行 → 回复。

接入 EventPipeline:群聊/私聊消息在 _is_bot_self 检查之前调用 handle_message。
"""

from __future__ import annotations

import asyncio
import hashlib
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Awaitable, Callable

from neobot_contracts.ports.history import SentHistoryPort, SentRecord

from neobot_app.bot_accounts import bot_account_for_message, identity_text, primary_bot_account
from neobot_app.commands.builtin import build_builtin_commands
from neobot_app.commands.model import (
    CommandContext,
    CommandHandleResult,
    ConfigSaveResult,
)
from neobot_app.commands.permissions import PermissionManager
from neobot_app.commands.registry import CommandRegistry
from neobot_app.message.addressing import is_addressed_to_bot

SendCallback = Callable[[str, str, str, str | int | None], Awaitable[Any]]
ConfigSaveCallback = Callable[[list[str]], Awaitable[ConfigSaveResult]]
RestartCallback = Callable[[], Any]
ConfigReloadCallback = Callable[[], Awaitable[Any]]


class _PendingSends:
    """一次命令处理期间暂存的发送记录。

    命令回复在入站消息入队之前就发出去了；直接写进队列会让 transcript 出现
    「Bot 先回答、用户再发命令」的倒序。这里先暂存，由入口管线在入站消息
    入队后统一 flush。
    """

    __slots__ = ("records", "open")

    def __init__(self) -> None:
        self.records: list[SentRecord] = []
        self.open = True


_PENDING_SENT_RECORDS: ContextVar[_PendingSends | None] = ContextVar(
    "command_pending_sent_records", default=None
)


class CommandService:
    """命令系统入口与执行器。"""

    def __init__(
        self,
        *,
        config: Any,
        adapter: Any = None,
        registry: CommandRegistry | None = None,
        send_callback: SendCallback | None = None,
        config_save_callback: ConfigSaveCallback | None = None,
        logger: Any = None,
        register_builtins: bool = True,
        markdown_image_converter: Any = None,
        file_server: Any = None,
        sleep_service: Any = None,
        standby_service: Any = None,
        config_reload_callback: ConfigReloadCallback | None = None,
        screenshots: Any = None,
        image_output_dir: Any = None,
        help_cache_dir: Any = None,
        avatar_store: Any = None,
        sent_history: SentHistoryPort | None = None,
    ) -> None:
        self._config = config
        self._adapter = adapter
        self._registry = registry if registry is not None else CommandRegistry()
        self._permissions = PermissionManager(config)
        self._send_callback = send_callback
        self._config_save_callback = config_save_callback
        self._logger = logger
        self._restart_callback: RestartCallback | None = None
        self._markdown_image_converter = markdown_image_converter
        self._file_server = file_server
        self._sleep_service = sleep_service
        self._standby_service = standby_service
        self._config_reload_callback = config_reload_callback
        self._screenshots = screenshots
        self._image_output_dir = image_output_dir
        self._help_cache_dir = help_cache_dir
        #: 头像存储（管理员卡片只画头像、不列号码；见 commands/card.py）
        self._avatar_store = avatar_store
        #: 命令回复写入模型上下文的记录器（None = 不记录）。
        self._sent_history = sent_history
        if register_builtins:
            for command in build_builtin_commands(self):
                self._registry.register(command)

    # ── 注入 ──

    def set_restart_callback(self, callback: RestartCallback) -> None:
        """注入重启回调(/reboot 使用)。"""
        self._restart_callback = callback

    def set_sent_history(self, sent_history: SentHistoryPort | None) -> None:
        """注入/替换命令回复的上下文记录器（软重启后队列会重建）。"""
        self._sent_history = sent_history

    def request_restart(self) -> bool:
        if self._restart_callback is None:
            return False
        self._restart_callback()
        return True

    def set_config_reload_callback(self, callback: ConfigReloadCallback) -> None:
        """注入配置热重载回调（/reload 命令使用）。"""
        self._config_reload_callback = callback

    async def reload_config(self) -> dict[str, Any] | None:
        """触发不重启进程的配置热重载；未注入回调时返回 None。"""
        callback = self._config_reload_callback
        if callback is None:
            return None
        result = callback()
        if hasattr(result, "__await__"):
            result = await result
        return result if isinstance(result, dict) else None

    @property
    def permissions(self) -> PermissionManager:
        return self._permissions

    @property
    def registry(self) -> CommandRegistry:
        return self._registry

    @property
    def sleep_service(self) -> Any:
        """睡眠服务(/sleep /awake 命令使用;未注入时为 None)。"""
        return self._sleep_service

    @property
    def standby_service(self) -> Any:
        """待机服务(/standby /reboot 命令使用;未注入时为 None)。"""
        return self._standby_service

    @property
    def screenshots(self) -> Any:
        """HTML 卡片截图端口（/help 等图片命令使用）。

        未显式注入时回落到 html_card 的模块级默认（组合根用 set_screenshots 注入）；
        两者都没有时返回 None，调用方走降级链。
        """
        if self._screenshots is not None:
            return self._screenshots
        try:
            from neobot_app.runtime.html_card import get_screenshots

            return get_screenshots()
        except Exception:  # pragma: no cover - 导入失败等同不可用
            return None

    def set_screenshots(self, port: Any) -> None:
        """注入/替换截图端口（软重启后浏览器实例被重建时刷新）。"""
        self._screenshots = port

    @property
    def avatars(self) -> Any:
        """头像存储（命令卡片画头像用）。

        未注入时为 None：卡片回落首字母色块，**任何情况下都不改用 QQ 号占位**
        （见 commands/card.py 的 avatar_fragment）。
        """
        return self._avatar_store

    def set_avatar_store(self, store: Any) -> None:
        """注入/替换头像存储（软重启后 AvatarStore 被重建时刷新）。"""
        self._avatar_store = store

    @property
    def help_cache_dir(self) -> Any:
        """/help 缓存目录覆盖（测试注入）；None 表示 <DATA_DIR>/cache/help。"""
        return self._help_cache_dir

    # ── 消息入口 ──

    async def handle_message(
        self,
        message: Any,
        *,
        kind: str,
        queue_key: str,
    ) -> CommandHandleResult:
        """处理一条消息，返回是否已消费及是否需同步触发回复管线。

        命令同步回复产生的发送记录会暂存在结果里（``sent_records``），由
        入站管线在消息入队之后调用 :meth:`flush_sent_records` 写入上下文。
        """
        pending = _PendingSends()
        token = _PENDING_SENT_RECORDS.set(pending)
        try:
            result = await self._handle_message(message, kind=kind, queue_key=queue_key)
        except BaseException:
            # 异常路径没有入口管线帮忙 flush：已成功发出的回复不能丢，
            # 立即写入（此时用户消息未必入队，但「记下来」优先于「顺序」）。
            pending.open = False
            self.flush_sent_records(pending.records)
            raise
        finally:
            _PENDING_SENT_RECORDS.reset(token)
            pending.open = False
        if pending.records and result is not None:
            result.sent_records = pending.records
            # 兜底：调用方没有 flush（例如直接调用 handle_message 的脚本/测试）
            # 时，下一个事件循环 tick 自行写入；入口管线是同步 flush，会先清空。
            try:
                asyncio.get_running_loop().call_soon(
                    self.flush_sent_records, pending.records
                )
            except RuntimeError:  # pragma: no cover - handle_message 总是运行在事件循环里
                self.flush_sent_records(pending.records)
        return result

    def flush_sent_records(self, records: list[SentRecord] | None) -> None:
        """把暂存的发送记录写入上下文（由入站消息入队后调用）。"""
        if not records:
            return
        while records:
            record = records.pop(0)
            history = self._sent_history
            if history is None:
                continue
            try:
                history.record(record)
            except Exception as exc:  # pragma: no cover - 记录器自身保证不抛
                self._log(f"命令回复写入上下文失败: {exc}")

    async def _handle_message(
        self,
        message: Any,
        *,
        kind: str,
        queue_key: str,
    ) -> CommandHandleResult:
        """handle_message 的实际实现（解析、权限、执行与发送）。

        - 群聊:必须被 @bot 且文本为命令形态
        - 私聊:文本为命令形态即可
        - 非命令形态 / 未注册命令:返回 consumed=False(移交正常管线)
        """
        at_qqs = self._collect_at_qqs(message)
        text = self._message_text(message)

        # 触发条件:群聊需被 @bot（官方通道取 mentioned_self 权威结论，
        # 其余按显式 at 段；官方群全量消息没有 @ 时不能当命令触发）
        if kind == "group":
            if not is_addressed_to_bot(message, self._config):
                return CommandHandleResult(consumed=False)
        elif kind not in ("private", "friend"):
            return CommandHandleResult(consumed=False)

        user_id = identity_text(getattr(message, "user_id", None))
        bot_account = self._bot_account(message)
        parsed = self._registry.match(text)
        if parsed is None:
            # 非命令形态(如"大家 /help"):移交正常管线
            return CommandHandleResult(consumed=False)
        command, raw_args, args = parsed
        if command is None:
            # / 开头但命令未注册:移交正常管线
            return CommandHandleResult(consumed=False)
        # 权限检查先于参数补全：未授权用户不应看到通配符的歧义提示。
        if not self._permissions.can(user_id, command.permission):
            await self._send_text(
                kind, queue_key,
                f"你没有权限使用 {command.display_name}"
                f"(需要权限:{_permission_label(command.permission)})",
                at_user_id=user_id,
                origin=f"command:{command.name}",
                bot_account=bot_account,
            )
            return CommandHandleResult(consumed=True)

        resolved = []
        at_slots = getattr(command, "at_args", ()) or ()
        if at_slots:
            at_targets = self._collect_at_targets(message)
            self_tokens = {"self", "自己", "本人"}
            # 只认 at 槽位上的 self，避免把普通文本参数里的「自己/本人」吞掉。
            self_index = next(
                (slot for slot in sorted(at_slots) if slot < len(args) and str(args[slot]).casefold() in self_tokens),
                None,
            )
            if self_index is not None:
                args.pop(self_index)
                resolved = [user_id]
            elif at_targets:
                resolved = list(at_targets)
            elif bool(getattr(message, "official_at_event", False)):
                await self._send_text(
                    kind,
                    queue_key,
                    "无法判断你是否 @ 了别人：本群官方 bot 只收到 @ 事件，平台不提供被 @ 用户信息。\n"
                    f"操作自己请在参数中加入 self（用法：/{command.name} {command.usage}）；"
                    "操作别人请让对方本人发送。",
                    at_user_id=user_id,
                    origin=f"command:{command.name}",
                    bot_account=bot_account,
                )
                return CommandHandleResult(consumed=True)
            else:
                resolved = []
            for index, slot in enumerate(sorted(at_slots)):
                if index < len(resolved):
                    args.insert(min(slot, len(args)), resolved[index])

        context = CommandContext(
            service=self,
            kind=kind,
            conv_id=queue_key,
            user_id=user_id,
            command=command,
            raw_args=raw_args,
            args=args,
            at_qqs=sorted(at_qqs),
            message=message,
            bot_account=bot_account,
        )
        context.at_args_resolved = list(resolved)
        context.at_args_slots = tuple(sorted(at_slots))
        try:
            result_text = await command.handler(context)
        except Exception as exc:
            self._log(f"命令 /{command.name} 执行失败: {exc}")
            result_text = "命令执行失败，请稍后重试"

        if command.sync_reply or context.sync_reply:
            # 同步触发回复管线:结果作为背景内容交给主 Agent 处理
            # context.sync_reply 为 handler 的按次覆盖（spec(5) §4.1 / D1）
            background = f"命令 /{command.name} 执行结果:\n{result_text}"
            return CommandHandleResult(
                consumed=True, background=background, sync_reply_fallback=context.sync_reply_fallback
            )

        if result_text is not None:
            # handler 返回 None 表示已自行发送回复(如图片),不再重复发送
            await self._send_text(
                kind,
                queue_key,
                result_text,
                at_user_id=user_id,
                origin=f"command:{command.name}",
                bot_account=bot_account,
            )
        return CommandHandleResult(consumed=True)

    # ── 消息解析辅助 ──

    def _bot_account(self, message: Any = None) -> int:
        """当前消息对应的 bot 账号：统一由提供者解析（self_id/通道/config 细节不可见）。"""
        if message is not None:
            return bot_account_for_message(message, self._config)
        return primary_bot_account(self._config)

    @staticmethod
    def _segment_type(segment: Any) -> str:
        value = (
            segment.get("type")
            if isinstance(segment, dict)
            else getattr(segment, "type", None)
        )
        value = getattr(value, "value", value)
        return str(value or "")

    @staticmethod
    def _segment_data(segment: Any) -> dict[str, Any]:
        if isinstance(segment, dict):
            data = segment.get("data", {}) or {}
            return data if isinstance(data, dict) else {}
        data = getattr(segment, "data", None)
        if isinstance(data, dict):
            return data
        return {}

    def _collect_at_targets(self, message: Any) -> list[str]:
        """按出现顺序返回非 bot 的 @ 目标（openid/QQ 字符串），供 at_args 通配符。"""
        bot_id = identity_text(self._bot_account(message))
        targets: list[str] = []
        for qq in message.message or ():
            segment_type = self._segment_type(qq)
            if segment_type not in ("at", "mention"):
                continue
            value = identity_text(self._segment_data(qq).get("qq") or self._segment_data(qq).get("user_id"))
            if value and value not in {bot_id, "0", "all"}:
                targets.append(value)
        return targets

    @staticmethod
    def _collect_at_qqs(message: Any) -> set[str]:
        """收集消息中 at 段的本地 ID（openid 或 QQ 号），统一按字符串返回。"""
        result: set[str] = set()
        segments = getattr(message, "message", None)
        if not segments:
            return result
        for segment in segments:
            if CommandService._segment_type(segment) not in ("at", "mention"):
                continue
            data = CommandService._segment_data(segment)
            text = identity_text(data.get("qq") or data.get("user_id"))
            if text and text != "0" and text != "all":
                result.add(text)
        return result

    @staticmethod
    def _message_text(message: Any) -> str:
        """提取消息的纯文本(不含 at/图片等段)。"""
        parts: list[str] = []
        segments = getattr(message, "message", None)
        if not segments:
            return ""
        for segment in segments:
            segment_type = CommandService._segment_type(segment)
            if segment_type in ("at", "mention"):
                # at 段在纯文本里取出后不能直接消失：否则「/linkqq@某人 123」
                # 这种没有显式空格的输入会拼成「/linkqq123」，命令无法触发。
                parts.append(" ")
                continue
            if segment_type != "text":
                continue
            data = CommandService._segment_data(segment)
            text = data.get("text")
            if text:
                parts.append(str(text))
        return "".join(parts)

    # ── 发送与日志 ──

    async def reply_to(
        self,
        kind: str,
        conv_id: str,
        text: str,
        *,
        at_user_id: str | int | None,
        origin: str = "",
        bot_account: int = 0,
    ) -> None:
        await self._send_text(
            kind,
            conv_id,
            text,
            at_user_id=at_user_id,
            origin=origin,
            bot_account=bot_account,
        )

    async def send_markdown_image(
        self,
        kind: str,
        conv_id: str,
        markdown: str,
        *,
        at_user_id: str | int | None = None,
    ) -> bool:
        """将 markdown 渲染为图片发送;成功返回 True,失败返回 False(调用方降级)。

        依赖 markdown_image_converter 与 file_server;任一缺失即返回 False。
        """
        if (
            self._markdown_image_converter is None
            or self._file_server is None
            or self._adapter is None
        ):
            return False
        try:
            image_path = await self._markdown_image_converter.convert(markdown)
        except Exception as exc:
            self._log(
                "命令图片渲染失败，将改用文本回复", kind=kind, conversation_id=conv_id, error=str(exc), level="info"
            )
            return False

        return await self._send_image_path(
            kind, conv_id, image_path, at_user_id=at_user_id
        )

    async def send_image_bytes(
        self,
        kind: str,
        conv_id: str,
        data: bytes,
        *,
        at_user_id: str | int | None = None,
        filename: str | None = None,
    ) -> bool:
        """把 PNG 字节落盘后作为图片发送;成功返回 True,失败返回 False(调用方降级)。

        与 send_markdown_image 同源：同样依赖 file_server 与 adapter,任一缺失即 False。
        """
        if not data or self._file_server is None or self._adapter is None:
            return False
        try:
            image_path = self._write_image_bytes(data, filename)
        except Exception as exc:
            self._log(
                "命令卡片保存失败，将改用文本回复", kind=kind, conversation_id=conv_id, error=str(exc), level="info"
            )
            return False
        return await self._send_image_path(
            kind, conv_id, image_path, at_user_id=at_user_id
        )

    def _card_image_dir(self) -> Path:
        """卡片图片的输出目录：显式注入 > markdown 图片目录 > DATA_DIR/card_images。"""
        if self._image_output_dir is not None:
            return Path(self._image_output_dir)
        converter_dir = getattr(self._markdown_image_converter, "_output_dir", None)
        if converter_dir:
            return Path(converter_dir)
        from neobot_app.core import DATA_DIR

        return Path(DATA_DIR) / "card_images"

    def _write_image_bytes(self, data: bytes, filename: str | None) -> Path:
        directory = self._card_image_dir()
        directory.mkdir(parents=True, exist_ok=True)
        name = filename or f"card_{hashlib.sha256(data).hexdigest()[:16]}.png"
        target = directory / name
        try:
            if target.is_file() and target.read_bytes() == data:
                return target
        except OSError:  # pragma: no cover - 读失败按需要重写处理
            pass
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_bytes(data)
        tmp.replace(target)
        return target

    async def _send_image_path(
        self, kind: str, conv_id: str, image_path: Any, *, at_user_id: str | int | None
    ) -> bool:
        from neobot_app.utils.media_sender import prepare_image_segment

        from neobot_contracts.models import ConversationRef

        segments: list[dict[str, Any]] = []
        at_id = identity_text(at_user_id)
        if kind == "group" and at_id:
            segments.append({"type": "at", "data": {"qq": at_id}})
        try:
            segments.append(prepare_image_segment(self._file_server, Path(image_path)))
        except Exception as exc:
            self._log(f"命令图片注册失败: {exc}")
            return False
        conv_ref = ConversationRef(
            kind="group" if kind == "group" else "private", id=str(conv_id)
        )
        try:
            from neobot_app.reply.sender import send_response_ok

            result = await self._adapter.send(conv_ref, segments)
            if not send_response_ok(result):
                message = getattr(result, "message", "") or getattr(result, "wording", "")
                self._log(f"命令图片发送失败: {message or '未知错误'}")
                return False
            # 图片卡片同样要写回上下文：否则 /help 卡片发出去后模型不知道已经发过，
            # 下一轮可能再发一次（文本回复一直有记录，图片曾经完全没有）。
            self._record_sent(
                conv_ref,
                f"[图片:{Path(image_path)}]",
                origin=f"command:image:{kind}",
                bot_account=0,
                result=result,
            )
            return True
        except Exception as exc:
            self._log(f"命令图片发送失败: {exc}")
            return False

    async def _send_text(
        self,
        kind: str,
        conv_id: str,
        text: str,
        *,
        at_user_id: str | int | None,
        origin: str = "",
        bot_account: int = 0,
    ) -> None:
        if self._send_callback is not None:
            await self._send_callback(kind, conv_id, text, at_user_id)
            return
        if self._adapter is None:
            return
        from neobot_contracts.models import ConversationRef

        segments: list[dict[str, Any]] = []
        at_id = identity_text(at_user_id)
        if kind == "group" and at_id:
            segments.append({"type": "at", "data": {"qq": at_id}})
        if text:
            segments.append({"type": "text", "data": {"text": text}})
        if not segments:
            return
        conv_ref = ConversationRef(kind="group" if kind == "group" else "private", id=str(conv_id))
        try:
            result = await self._adapter.send(conv_ref, segments)
        except Exception as exc:
            self._log(f"命令回复发送失败: {exc}")
            return
        self._record_sent(
            conv_ref,
            text,
            origin=origin,
            bot_account=bot_account,
            result=result,
        )

    def _record_sent(
        self,
        conv_ref: Any,
        text: str,
        *,
        origin: str,
        bot_account: int,
        result: Any,
    ) -> None:
        """把真实发送成功的命令回复写入模型上下文（失败只记日志，不外抛）。"""
        history = self._sent_history
        if history is None or not str(text or "").strip():
            return
        try:
            from neobot_app.reply.sender import send_response_ok

            if not send_response_ok(result):
                return
            record = SentRecord(
                conversation=conv_ref,
                text=text,
                origin=origin or "command:unknown",
                kind="command",
                bot_account=bot_account,
                message_id=_response_message_id(result),
            )
            # 网关批次已开启时直接入批：命令 handler 里可能先 ctx.reply 再
            # ctx.send，按调用顺序入批才能还原真实发送顺序；批次关闭后由网关
            # 在用户消息入队之后统一写入。
            from neobot_app.message.history_recorder import CURRENT_SENT_BATCH

            batch = CURRENT_SENT_BATCH.get()
            if batch is not None and batch.open:
                history.record(record)
                return
            pending = _PENDING_SENT_RECORDS.get()
            if pending is not None and pending.open:
                pending.records.append(record)
                return
            history.record(record)
        except Exception as exc:  # pragma: no cover - 记录器自身保证不抛，兜底防扩散
            self._log(f"命令回复写入上下文失败: {exc}")

    async def save_sub_admins(self, new_list: list[str]) -> ConfigSaveResult:
        """保存次级管理员列表(经注入的回调,含配置写回与热重载)。

        回调返回 ConfigSaveResult：只有 ok=True 才代表磁盘上确实写成功了。
        """
        if self._config_save_callback is None:
            return ConfigSaveResult(ok=False, error="配置保存能力未注入")
        return await self._config_save_callback(new_list)

    def config_path_hint(self) -> str:
        """配置文件路径提示（命令回复里帮助用户定位问题）。"""
        path = getattr(self._config, "config_path", None)
        if path:
            return str(path)
        try:
            from neobot_app.core import CONFIG_FILE

            return str(CONFIG_FILE)
        except Exception:  # pragma: no cover - 导入失败时不影响命令
            return "data/config.toml"

    def _log(self, message: str, *, level: str = "warning", **fields: Any) -> None:
        logger = self._logger
        if logger is None:
            return
        try:
            getattr(logger, level)(message, **fields)
        except Exception:
            pass


def _permission_label(level: int) -> str:
    from neobot_app.commands.model import permission_name

    return permission_name(level)


def _response_message_id(result: Any) -> str | int | None:
    """从适配器发送响应里取真实 message_id；拿不到返回 None。"""
    data = getattr(result, "data", None)
    if data is not None:
        message_id = getattr(data, "message_id", None)
        if message_id is not None:
            return message_id
    if isinstance(result, dict):
        payload = result.get("data")
        if isinstance(payload, dict):
            message_id = payload.get("message_id")
            if message_id is not None:
                return message_id
    message_id = getattr(result, "message_id", None)
    return message_id if message_id is not None else None
