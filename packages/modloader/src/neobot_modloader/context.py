from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping
from uuid import uuid4

from pydantic import BaseModel

from neobot_adapter.model.response import SendMsgResponse
from neobot_contracts.models import ConversationRef
from neobot_contracts.ports.history import NullSentHistory, SentHistoryPort, SentRecord
from neobot_contracts.ports.logging import Logger, NullLogger
from neobot_contracts.ports.output import NullOutput, OutputPort
from neobot_contracts.ports.screenshot import ScreenshotPort
from neobot_modloader.service_registry import ServiceAccess
from neobot_modloader.generation import RuntimeGeneration
from neobot_modloader.loading.models import OFFICIAL_SOURCE, THIRD_PARTY_SOURCE
from neobot_modloader.management import PluginControlFacade
from neobot_modloader.message import Message, MessageChain, MessageSegment, normalize_message_payload
from neobot_modloader.messaging import PluginMessaging
from neobot_modloader.plugins.agents import PluginAgentRegistrar
from neobot_modloader.users import UserDirectory

MessagePayload = (
    str | Message | MessageChain | MessageSegment | Mapping[str, Any] | Iterable[MessageSegment | Mapping[str, Any]]
)


class MarkdownSkillRegistrar:
    """插件 Markdown Skill 注册器（owner 为插件名，卸载时自动清理）。

    注册表由组合根在软重启时整体替换，因此这里保存"注册批次"而不只保存注册表
    引用：代际切换时把同一批 Skill 重放到新注册表，插件无需重新加载。
    """

    def __init__(
        self,
        *,
        plugin_name: str,
        registry: Any | None = None,
        registry_provider: Any | None = None,
        record_cleanup: Any | None = None,
    ) -> None:
        self._plugin_name = plugin_name
        self._static_registry = registry
        self._registry_provider = registry_provider
        self._registrations: list[tuple[Any, list[Any]]] = []
        self._record_cleanup = record_cleanup

    def _current_registry(self) -> Any | None:
        if self._registry_provider is not None:
            return self._registry_provider()
        return self._static_registry

    @property
    def available(self) -> bool:
        """共享 Skill 注册表是否已注入。"""
        return self._current_registry() is not None

    @property
    def _registered(self) -> bool:
        """是否仍有已注册批次（注册失败不置位；清理失败保留以便重试）。"""
        return bool(self._registrations)

    def register(self, skills: list[Any]) -> None:
        registry = self._current_registry()
        if registry is None:
            raise RuntimeError("Markdown skill registry is not available")
        if not skills:
            return
        batch = list(skills)
        registry.register_many(self._plugin_name, batch)
        self._registrations.append((registry, batch))
        if self._record_cleanup is not None:
            self._record_cleanup(self.unregister_all)

    def rebind(self, previous: Any, current: Any) -> None:
        """代际切换：把旧注册表上的注册批次迁到新注册表。"""
        if current is None or current is previous:
            return
        moved: list[list[Any]] = []
        updated: list[tuple[Any, list[Any]]] = []
        for registry, batch in self._registrations:
            if registry is previous:
                registry.unregister_owner(self._plugin_name)
                moved.append(batch)
                updated.append((current, batch))
            else:
                updated.append((registry, batch))
        self._registrations = updated
        for batch in moved:
            current.register_many(self._plugin_name, list(batch))

    def unregister_all(self) -> None:
        for registry, _batch in self._registrations:
            unregister = getattr(registry, "unregister_owner", None)
            if callable(unregister):
                unregister(self._plugin_name)
        self._registrations.clear()


_PERMISSION_NAMES = {
    0: "所有人",
    1: "次级管理员",
    2: "超级管理员",
}


def _permission_name(level: int) -> str:
    return _PERMISSION_NAMES.get(int(level), f"等级{level}")


@dataclass
class PluginCommand:
    """注册桥的命令对象:字段与本体 Command 对齐,并自带 help 渲染属性。

    装饰器用法需要构造命令对象，而 modloader 不能依赖 neobot_app；因此这里
    保持同形字段（display_name / help_line / source），使命令服务与 /help
    无需区分命令来自本体还是插件。
    """

    name: str
    description: str = ""
    handler: Any = None
    permission: int = 0
    usage: str = ""
    params: tuple[tuple[str, str], ...] = ()
    #: @ 用户参数槽位（与本体 Command.at_args 同义；命令服务统一解析/补全）。
    at_args: tuple[int, ...] = ()
    sync_reply: bool = False
    aliases: tuple[str, ...] = ()
    source: str = ""

    @property
    def display_name(self) -> str:
        return f"/{self.name}"

    @property
    def source_label(self) -> str:
        return f"[来源: {self.source}]" if self.source else ""

    @property
    def help_line(self) -> str:
        usage = f" {self.usage}" if self.usage else ""
        source = f" {self.source_label}" if self.source_label else ""
        return f"{self.display_name}{usage} — {self.description} [权限:{_permission_name(self.permission)}]{source}"


class PluginCommandRegistrar:
    """插件命令注册器:先试原名、重名才追加插件名前缀,卸载时清理。

    用法::

        @ctx.app_commands.register("ping", description="响应测试")
        async def _ping(ctx: Any) -> str:
            return "pong"

    或::

        ctx.app_commands.register(
            Command(name="ping", description="响应测试", handler=_ping)
        )

    命名语义（spec(4) R26 / D21，**破坏性变更**）:

    * 默认 prefixed=False:先试原名;只有原名(或其别名)与既有命令冲突时,
      才回退为 {plugin}__{name};两者都被占用则只记 warning 并跳过,
      **不抛异常、不阻断插件加载**;
    * prefixed=True:保留改造前的旧语义,**一律**加 {plugin}__ 前缀,
      既有第三方插件可用该开关保持原有命令名;
    * 成功注册后把插件名写入 command.source,/help 据此追加 [来源: <plugin>]
      标记(本体命令不带标记)。
    """

    def __init__(
        self,
        *,
        plugin_name: str,
        registry: Any | None,
        record_cleanup: Any | None,
        logger: Any | None = None,
    ) -> None:
        self._plugin_name = plugin_name
        self._registry = registry
        self._record_cleanup = record_cleanup
        self._logger = logger
        self._registered: set[str] = set()
        #: 因重名被改名的命令:((请求名, 实际名), ...),面板「插件 → 详情」展示
        self._renames: list[tuple[str, str]] = []

    @property
    def available(self) -> bool:
        return self._registry is not None

    def _command_name(self, name: str) -> str:
        return f"{self._plugin_name}__{name}"

    def renames(self) -> list[tuple[str, str]]:
        """因重名被自动改名的命令(请求名 -> 实际名)。"""
        return list(self._renames)

    def _warn(self, message: str) -> None:
        logger = self._logger
        if logger is None:
            return
        try:
            logger.warning(message)
        except Exception:  # pragma: no cover - 日志失败不影响注册
            pass

    def register(self, command: Any = None, *, prefixed: bool = False, **kwargs: Any):
        """注册命令。

        * register(command) / register(command, prefixed=True):直接注册;
        * register("ping", description=..., permission=...):装饰器用法,
          返回一个装饰器,把被装饰函数作为 handler。

        默认 prefixed=False:先试原名,冲突才加 {plugin}__ 前缀。
        """
        if command is None or isinstance(command, str):
            requested = command if isinstance(command, str) else str(kwargs.pop("name", ""))
            return self._decorator(requested, prefixed=prefixed, kwargs=kwargs)
        self._register_command(command, prefixed=prefixed)
        return None

    def _decorator(self, name: str, *, prefixed: bool, kwargs: dict[str, Any]):
        def _decorate(handler: Any) -> Any:
            self._register_command(
                PluginCommand(
                    name=name,
                    description=str(kwargs.get("description") or ""),
                    usage=str(kwargs.get("usage") or ""),
                    permission=int(kwargs.get("permission", 0)),
                    sync_reply=bool(kwargs.get("sync_reply", False)),
                    aliases=tuple(kwargs.get("aliases") or ()),
                    params=tuple(kwargs.get("params") or ()),
                    at_args=tuple(kwargs.get("at_args") or ()),
                    handler=handler,
                ),
                prefixed=prefixed,
            )
            return handler

        return _decorate

    def _register_command(self, command: Any, *, prefixed: bool) -> str | None:
        """按 spec(4) 4.11.2 的语义注册;全部失败时返回 None(不抛异常)。"""
        if self._registry is None:
            raise RuntimeError("命令注册表不可用(未注入 app_commands)")
        requested = str(getattr(command, "name", "") or "")
        if not requested:
            self._warn(f"命令名为空,跳过注册: plugin={self._plugin_name}")
            return None
        if prefixed:
            candidates = [self._command_name(requested)]
        else:
            candidates = [requested, self._command_name(requested)]
        for actual in candidates:
            command.name = actual
            try:
                self._registry.register(command)
            except ValueError:
                continue
            except Exception as exc:  # 注册表异常同样不得阻断插件加载
                self._warn(
                    f"命令注册失败,跳过: plugin={self._plugin_name} requested={requested} actual={actual} error={exc}"
                )
                return None
            self._registered.add(actual)
            try:
                command.source = self._plugin_name
            except Exception:  # pragma: no cover - 只读对象时忽略来源标记
                pass
            if self._record_cleanup is not None:
                self._record_cleanup(self.unregister_all)
            if not prefixed and actual != requested:
                # 只有「因冲突回退」才算重命名；prefixed=True 是旧语义的常规前缀化
                self._renames.append((requested, actual))
                self._warn(f"命令因重名被重命名: plugin={self._plugin_name} requested=/{requested} actual=/{actual}")
            return actual
        self._warn(
            f"原名与来源前缀名均被占用,跳过注册: plugin={self._plugin_name} "
            f"requested=/{requested} fallback=/{candidates[-1]}"
        )
        return None

    def unregister_all(self) -> None:
        if self._registry is None:
            return
        for name in list(self._registered):
            self._registry.unregister(name)
        self._registered.clear()
        self._renames.clear()


class PluginHistoryFacade:
    """插件手动补记/通知入口（``ctx.history``）。

    自动记录覆盖 ``ctx.send`` / ``ctx.reply``；插件绕过它们直接调用适配器时，
    用这里的 ``record`` 补记。两者都只做「写入」，失败只记插件日志。
    """

    def __init__(self, context: "RuntimePluginContext") -> None:
        self._context = context

    def record(
        self,
        conversation: ConversationRef,
        text: str,
        *,
        origin: str = "",
        message_id: str | int | None = None,
    ) -> None:
        """补记一条已经真实发出的消息（显式写入，允许覆盖默认值）。"""
        self._context._record_manual(
            conversation, text, origin=origin, message_id=message_id, kind="plugin"
        )

    def note(self, conversation: ConversationRef, text: str, *, source: str = "") -> None:
        """只告诉模型「发生了什么」，不冒充 Bot 发言；不落库、重启即失。"""
        self._context._record_manual(
            conversation, text, origin=source, message_id=None, kind="note"
        )


class RuntimePluginContext(PluginMessaging):
    """新 Plugin API 的内部运行时上下文。"""

    def __init__(
        self,
        *,
        plugin_name: str,
        plugin_dir: Path,
        data_dir: Path,
        config: Mapping[str, Any] | None,
        logger: Logger | None,
        adapter: Any,
        hook_bus: Any | None = None,
        record_subscription: Any | None = None,
        agent_registry: Any | None = None,
        record_agent_registration: Any | None = None,
        plugin_registry: Any | None = None,
        output: OutputPort | None = None,
        host: Any | None = None,
        file_server: Any | None = None,
        media_sender: Any | None = None,
        plugin_control: PluginControlFacade | None = None,
        markdown_skill_registry: Any | None = None,
        record_skill_cleanup: Any | None = None,
        screenshots: ScreenshotPort | None = None,
        app_commands: Any | None = None,
        source: str = THIRD_PARTY_SOURCE,
        generation_provider: Any | None = None,
        history: SentHistoryPort | None = None,
    ) -> None:
        super().__init__()
        self._plugin_name = plugin_name
        self._source = str(source or THIRD_PARTY_SOURCE)
        self._plugin_dir = plugin_dir
        self._data_dir = data_dir
        self._config = dict(config or {})
        self._logger = logger or NullLogger()
        self._adapter = adapter
        self.users = UserDirectory(adapter)
        self._hook_bus = hook_bus
        self._record_subscription = record_subscription or (lambda _subscription: None)
        self._plugins = plugin_registry
        self._output = output or NullOutput()
        self._host = host
        self._file_server = file_server
        self._media_sender = media_sender
        self._plugin_control = plugin_control
        if generation_provider is None:
            # 兼容直接构造上下文的测试/旧调用：静态代际，不参与重绑。
            static_generation = RuntimeGeneration(
                agent_registry=agent_registry,
                skills_registry=markdown_skill_registry,
                screenshots=screenshots,
            )
            self._generation_provider = lambda: static_generation
        else:
            self._generation_provider = generation_provider
        self._app_commands = app_commands
        self._history = history or NullSentHistory()
        self._history_facade = PluginHistoryFacade(self)
        self._data_dir.mkdir(parents=True, exist_ok=True)
        self.agents = PluginAgentRegistrar(
            plugin_name=plugin_name,
            registry=agent_registry,
            registry_provider=lambda: self._generation_provider().agent_registry,
            record_registration=record_agent_registration,
        )
        self.markdown_skills = MarkdownSkillRegistrar(
            plugin_name=plugin_name,
            registry=markdown_skill_registry,
            registry_provider=lambda: self._generation_provider().skills_registry,
            record_cleanup=record_skill_cleanup,
        )
        self.app_commands = PluginCommandRegistrar(
            plugin_name=plugin_name,
            registry=app_commands,
            record_cleanup=record_skill_cleanup,
            logger=self._logger,
        )

    @property
    def plugin_name(self) -> str:
        return self._plugin_name

    @property
    def source(self) -> str:
        """插件来源：official（随本体分发）/ third_party（数据目录安装）。"""
        return self._source

    @property
    def official(self) -> bool:
        return self._source == OFFICIAL_SOURCE

    @property
    def plugin_dir(self) -> Path:
        return self._plugin_dir

    @property
    def data_dir(self) -> Path:
        return self._data_dir

    @property
    def config(self) -> Mapping[str, Any]:
        return self._config

    @property
    def screenshots(self) -> ScreenshotPort | None:
        """当前代际的截图端口；软重启后自动指向新对象。"""
        return self._generation_provider().screenshots

    def on_generation_change(self, previous: RuntimeGeneration, current: RuntimeGeneration) -> None:
        """代际切换：把插件注册的 Agent / Markdown Skill 迁到新对象上。

        截图端口等"读时解析"的依赖无需迁移；命令注册表属核心对象也不迁移。
        """
        if current.agent_registry is not previous.agent_registry:
            self.agents.rebind(previous.agent_registry, current.agent_registry)
        if current.skills_registry is not previous.skills_registry:
            self.markdown_skills.rebind(previous.skills_registry, current.skills_registry)

    @property
    def logger(self) -> Logger:
        return self._logger

    @property
    def adapter(self) -> Any:
        return self._adapter

    @property
    def hook_bus(self) -> Any:
        return self._hook_bus

    @property
    def plugins(self) -> Any:
        return self._plugins

    def require_plugin(self, name: str, specifier: str = "") -> Any:
        """取得前置插件句柄（依赖它的功能时使用）。

        ::

            handle = ctx.require_plugin("dashboard", ">=1.0.0")
            await handle.call("web.register_extension", {"extension": extension})

        前置插件不存在 / 未就绪 / 版本不满足时抛 PluginDependencyError。
        """
        if self._plugins is None:
            raise RuntimeError("插件注册表不可用")
        return self._plugins.require(name, specifier)

    def agent_reply(self, background: str = "", *, preactivate: Any = ()) -> bool:
        """把本轮交回主回复管线（插件消息处理器用）。

        语义与 `CommandContext.sync_reply` 一致：不发固定文本，把「事实 + 提示词」
        作为背景交给主回复管线，由模型组织回复；preactivate 里列出的技能名会在
        本轮回复构建工具表时被按需激活，使对应的 {plugin}__{tool} 立即可调用。

        只能在插件消息处理器（事件分发期间）里调用；其它时机调用返回 False，
        **绝不抛异常**（消息路径上的失败只是「这次不生效」）。
        """
        from neobot_modloader.agent_intent import request_agent_reply

        return request_agent_reply(background, preactivate=preactivate)

    @property
    def services(self) -> ServiceAccess:
        return ServiceAccess(self._host.services)

    @property
    def plugin_host(self) -> Any:
        return self._host

    @property
    def plugin_control(self) -> PluginControlFacade | None:
        return self._plugin_control

    @property
    def output(self) -> OutputPort:
        return self._output

    @property
    def history(self) -> PluginHistoryFacade:
        """手动补记/告知模型的口子（``ctx.send/reply`` 已自动记录）。"""
        return self._history_facade

    def record_subscription(self, subscription: Any) -> None:
        self._record_subscription(subscription)

    async def send_private(
        self,
        user_id: int | str,
        message: MessagePayload,
        *,
        proactive: bool = False,
        record: bool | None = None,
    ) -> SendMsgResponse:
        """私聊发送；proactive / record 语义同 send()。"""
        return await self.send(
            ConversationRef(kind="private", id=str(user_id)),
            message,
            proactive=proactive,
            record=record,
        )

    async def send_group(
        self,
        group_id: int | str,
        message: MessagePayload,
        *,
        proactive: bool = False,
        record: bool | None = None,
    ) -> SendMsgResponse:
        """群聊发送；proactive / record 语义同 send()。"""
        return await self.send(
            ConversationRef(kind="group", id=str(group_id)),
            message,
            proactive=proactive,
            record=record,
        )

    async def send(
        self,
        conversation: ConversationRef,
        message: MessagePayload,
        *,
        proactive: bool = False,
        record: bool | None = None,
    ) -> SendMsgResponse:
        """向会话发送消息。

        proactive=True 表示这条消息不是对入站消息的回复（定时任务、开播通知
        这类后台推送）：官方 QQ 通道在没有被动回复窗口时会拒发，只能按主动
        消息发送；OneBot/local 后端忽略该语义。传 False 时保持普通回复路径，
        也不向适配器多传关键字参数，兼容只实现 send(conversation, message)
        的第三方适配器。

        record 控制这条消息是否写入模型上下文：None = 按宿主配置的插件默认
        策略；True/False = 显式开启/关闭（仍受总开关与 never/排除名单约束）。
        """
        payload = normalize_message_payload(message)
        if proactive:
            result = await self._adapter.send(conversation, payload, proactive=True)
        else:
            result = await self._adapter.send(conversation, payload)
        self._record_sent(
            conversation,
            self._render_payload_text(payload),
            result,
            proactive=proactive,
            record=record,
        )
        return result

    async def send_image(
        self,
        conversation: ConversationRef,
        *,
        path: Path | None = None,
        data: bytes | None = None,
        filename: str | None = None,
        proactive: bool = False,
        record: bool | None = None,
    ) -> SendMsgResponse:
        """发送图片；proactive 语义同 send()。

        定时/后台推送没有被动回复窗口时传 proactive=True，官方通道按主动消息
        发送；OneBot/local 后端忽略该语义。
        """
        if self._media_sender is None:
            raise RuntimeError("MediaSender not configured")
        # 只在需要主动消息时才传该参数，兼容未声明 proactive 的旧注入实现
        proactive_kwargs = {"proactive": True} if proactive else {}
        if path is not None:
            result = await self._media_sender.send_image(
                self._adapter, conversation, path=path, **proactive_kwargs
            )
            self._record_sent(
                conversation,
                "[图片]",
                result,
                proactive=proactive,
                record=record,
            )
            return result
        if data is not None:
            if self._file_server is None:
                raise RuntimeError("FileServer not configured")
            if not filename:
                raise ValueError("filename is required when sending raw data")
            if len(data) > 30_000_000:
                raise ValueError(f"Image data exceeds 30MB limit: {len(data)} bytes")
            suffix = Path(filename).suffix
            temp_path = self._data_dir / ".media_cache" / f"{uuid4().hex}{suffix}"
            temp_path.parent.mkdir(parents=True, exist_ok=True)
            try:
                temp_path.write_bytes(data)
                result = await self._media_sender.send_image(
                    self._adapter, conversation, path=temp_path, **proactive_kwargs
                )
                self._record_sent(
                    conversation,
                    "[图片]",
                    result,
                    proactive=proactive,
                    record=record,
                )
                return result
            finally:
                temp_path.unlink(missing_ok=True)
        raise ValueError("Must provide path or data+filename")

    async def send_audio(
        self,
        conversation: ConversationRef,
        *,
        path: Path,
        record: bool | None = None,
    ) -> SendMsgResponse:
        if self._media_sender is None:
            raise RuntimeError("MediaSender not configured")
        result = await self._media_sender.send_audio(
            self._adapter, conversation, path=Path(path)
        )
        self._record_sent(
            conversation, "[语音]", result, proactive=False, record=record
        )
        return result

    async def reply(
        self,
        event: dict[str, Any] | BaseModel,
        message: MessagePayload,
        *,
        record: bool | None = None,
    ) -> SendMsgResponse:
        """回复入站事件（自动记录时带上事件里的 bot 账号）。"""
        data = event.model_dump(mode="python") if isinstance(event, BaseModel) else dict(event)
        conversation = self.conversation_from_event(data)
        payload = normalize_message_payload(message)
        result = await self._adapter.send(conversation, payload)
        try:
            bot_account = int(data.get("self_id") or 0)
        except (TypeError, ValueError):
            bot_account = 0
        self._record_sent(
            conversation,
            self._render_payload_text(payload),
            result,
            proactive=False,
            record=record,
            bot_account=bot_account,
        )
        return result

    # ── 发送历史 ────────────────────────────────────────────────

    @property
    def _plugin_origin(self) -> str:
        return f"plugin:{self._plugin_name}"

    def _record_sent(
        self,
        conversation: ConversationRef,
        text: str,
        result: Any,
        *,
        proactive: bool,
        record: bool | None,
        bot_account: int = 0,
    ) -> None:
        if record is False or not self._send_ok(result):
            return
        self._record_manual(
            conversation,
            text,
            origin=self._plugin_origin,
            message_id=getattr(getattr(result, "data", None), "message_id", None),
            kind="plugin",
            explicit=record,
            proactive=proactive,
            bot_account=bot_account,
        )

    def _record_manual(
        self,
        conversation: ConversationRef,
        text: str,
        *,
        origin: str,
        message_id: str | int | None,
        kind: str,
        explicit: bool | None = True,
        proactive: bool = False,
        bot_account: int = 0,
    ) -> None:
        value = str(text or "")
        if not value.strip():
            return
        try:
            self._history.record(
                SentRecord(
                    conversation=conversation,
                    text=value,
                    origin=origin or self._plugin_origin,
                    kind=kind,
                    explicit=explicit,
                    proactive=proactive,
                    bot_account=bot_account,
                    message_id=message_id,
                )
            )
        except Exception as exc:  # pragma: no cover - 记录器自身保证不抛
            self.logger.warning(
                "插件发送记录未写入上下文",
                plugin=self._plugin_name,
                origin=origin,
                error_type=type(exc).__name__,
                error=str(exc),
            )

    @staticmethod
    def _send_ok(result: Any) -> bool:
        if result is False or result is None:
            return False
        status = getattr(result, "status", None)
        if status is None and isinstance(result, dict):
            status = result.get("status")
        return status != "failed"

    @staticmethod
    def _render_payload_text(payload: Any) -> str:
        """把消息负载渲染成写进上下文的纯文本。

        与 chatstream 的还原口径一致：只取 text 段，at/mention/reply 跳过
        （群命令回复带 @，原文里没有它）；图片/语音等用占位符。
        """
        if isinstance(payload, str):
            return payload
        parts: list[str] = []
        for segment in payload or []:
            if isinstance(segment, str):
                parts.append(segment)
                continue
            if isinstance(segment, dict):
                segment_type = segment.get("type")
                data = segment.get("data")
            else:
                segment_type = getattr(segment, "type", None)
                data = getattr(segment, "data", None)
            segment_type = str(getattr(segment_type, "value", segment_type) or "")
            text = data.get("text") if isinstance(data, dict) else getattr(data, "text", None)
            if segment_type == "text":
                if text is not None:
                    parts.append(str(text))
            elif segment_type == "image":
                parts.append("[图片]")
            elif segment_type in {"record", "audio"}:
                parts.append("[语音]")
            elif segment_type == "video":
                parts.append("[视频]")
            elif segment_type == "file":
                parts.append("[文件]")
            elif segment_type == "face":
                parts.append("[表情]")
        return "".join(parts)

    def conversation_from_event(self, event: dict[str, Any] | BaseModel) -> ConversationRef:
        data = event.model_dump(mode="python") if isinstance(event, BaseModel) else dict(event)
        message_type = data.get("message_type")
        if message_type == "private" and data.get("user_id") is not None:
            return ConversationRef(kind="private", id=str(data["user_id"]))
        if message_type == "group" and data.get("group_id") is not None:
            return ConversationRef(kind="group", id=str(data["group_id"]))
        if data.get("group_id") is not None:
            return ConversationRef(kind="group", id=str(data["group_id"]))
        if data.get("user_id") is not None:
            return ConversationRef(kind="private", id=str(data["user_id"]))
        raise ValueError(f"无法从事件推断会话: plugin={self.plugin_name}")
