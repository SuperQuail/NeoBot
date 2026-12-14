"""插件主机、回复编排器、事件管线、网关与应用组装"""

from __future__ import annotations

import inspect
from typing import TYPE_CHECKING, Any

from neobot_modloader import DefaultServiceRegistry, PluginHookBus, PluginHostFacade

from neobot_app.observability.logging import set_runtime_event_dispatcher
from neobot_app.observability.output import RuntimeOutput
from neobot_app.reply import ReplyOrchestrator
from neobot_app.runtime.application import NeoBotApplication
from neobot_app.runtime.connection_readiness import ConnectionReadinessProbe

if TYPE_CHECKING:
    from neobot_contracts.ports.screenshot import ScreenshotPort
from neobot_app.runtime.event_pipeline import EventPipeline
from neobot_app.runtime.gateway import EventGateway
from neobot_app.runtime.inbound_pipeline import InboundPipeline
from neobot_app.runtime.lifecycle_handler import LifecycleHandler
from neobot_app.runtime.notice_handler import NoticeHandler
from neobot_app.runtime.onebot_request_handler import OneBotRequestHandler
from neobot_app.runtime.reply_block import ReplyBlockRegistry
from neobot_app.config.schemas.bot import BotConfig as BotConfigSchema
from neobot_app.core import DATA_DIR, SRC_DATA_DIR
from neobot_app.prompt.store import sync_default_prompts
from neobot_app.utils.data_sync import sync_data_files
from neobot_app.utils.logger import get_module_logger

from neobot_app.bootstrap._providers import build_optional_agent_provider

logger = get_module_logger("bootstrap.pipeline")

#: 首次观察连接时愿意等待的秒数；超时只是状态，不影响启动成败。
_CONNECTION_WAIT_SECONDS = 30.0


def build_plugin_host(
    *,
    logger_factory: Any,
) -> dict[str, Any]:
    from neobot_app.runtime.speaking_policy import SpeakingPolicyRegistry

    speaking_policy = SpeakingPolicyRegistry()
    reply_block_registry = ReplyBlockRegistry()
    runtime_output = RuntimeOutput(logger=logger_factory.get_logger("app.output"))
    hook_bus = PluginHookBus(
        logger=logger_factory.get_logger("modloader.hooks"),
        record_ai_reply_block=reply_block_registry.block_event,
        output=runtime_output,
    )
    runtime_output.set_runtime_events(hook_bus)
    set_runtime_event_dispatcher(hook_bus.dispatch_envelope)

    host_facade = PluginHostFacade(
        events=hook_bus,
        output=runtime_output,
        services=DefaultServiceRegistry(),
    )

    host_facade.services.register("speaking_policy", speaking_policy, description="统一发言策略")

    return {
        "speaking_policy": speaking_policy,
        "reply_block_registry": reply_block_registry,
        "runtime_output": runtime_output,
        "hook_bus": hook_bus,
        "host_facade": host_facade,
        "services": host_facade.services,
    }


def register_host_services(host_facade: Any, services: dict[str, tuple[Any, str]]) -> None:
    """把本体组件登记到宿主服务注册表，供官方/第三方插件读取。

    services 形如 {名字: (对象, 说明)}；对象为 None 时跳过（表示该功能未启用）。
    """
    registry = getattr(host_facade, "services", None)
    if registry is None:
        return
    for name, (service, description) in services.items():
        if service is None:
            continue
        try:
            registry.register(name, service, description=description, override=True)
        except Exception as exc:
            logger.warning(f"注册宿主服务失败 ({name}): {exc}")


def register_config_reload_command(
    *,
    host_facade: Any,
    config: Any,
    on_reload: Any = None,
    hot_reload: Any = None,
) -> None:
    from neobot_app.bootstrap._config import _load_config
    from neobot_app.config.hot_reload import diff_snapshot, snapshot, summarize_changes
    from neobot_app.config.loader.manager import ConfigLoadError

    async def _reload_config(**kwargs: Any) -> dict[str, Any]:
        # `.env` 的值不进 config.toml 的配置快照，所以「只改环境变量」时下面的 diff
        # 是空的、一个消费者都不会被触发。调用方（面板保存 env）用它把
        # 「配置之外但必须重建」的路径显式带进来 —— 否则新凭据要等重启才生效（issue #74）。
        extra_changed_paths = tuple(
            str(item) for item in (kwargs.get("extra_changed_paths") or ()) if str(item)
        )
        try:
            before = snapshot(config)
        except Exception:
            before = None
        try:
            new_config = _load_config()
        except ConfigLoadError as exc:
            message = f"配置重载失败，保持旧配置生效：{exc}"
            logger.error(message)
            return {"status": "error", "message": message}
        config.reload(new_config)
        sync_data_files(SRC_DATA_DIR, DATA_DIR)
        sync_default_prompts(DATA_DIR, logger=logger)
        if callable(on_reload):
            try:
                result = on_reload()
                if inspect.isawaitable(result):
                    await result
            except Exception as exc:
                logger.warning(f"配置重载后处理失败: {exc}")
        await host_facade.lifecycle.fire("config.changed")

        changes = summarize_changes(diff_snapshot(before, config)) if before is not None else None

        # 构建期组件不会自己发现配置变了：按注册表把改动分发给声明关心的组件，
        # 让「在面板里改完就用」成立，而不是让用户自己判断该不该重启。
        reload_report = None
        if hot_reload is not None and (changes is not None or extra_changed_paths):
            changed_paths = [
                str(item["path"])
                for group in ("hot_reload", "needs_restart")
                for item in (changes or {}).get(group) or []
            ]
            changed_paths.extend(extra_changed_paths)
            try:
                report = await hot_reload.apply(config, changed_paths)
            except Exception as exc:
                logger.error(
                    "热重载分发失败",
                    error_type=type(exc).__name__,
                    error=str(exc),
                )
            else:
                reload_report = report.to_dict()
                if report.failed_count:
                    logger.warning(
                        f"热重载部分组件失败: {report.failed_count} 个",
                        failed=[item.name for item in report.failed],
                    )

        if changes is None:
            message = "配置已重载（部分生效）：运行时读取的配置立即生效，构建期组件需重启。"
        elif not changes["hot_reload_count"] and not changes["needs_restart_count"]:
            message = "配置已重载，本次没有检测到配置项变化。"
        else:
            message = (
                f"配置已热重载：{changes['hot_reload_count']} 项立即生效，"
                f"{changes['needs_restart_count']} 项需重启后生效。"
            )
        payload: dict[str, Any] = {
            "status": "ok",
            "message": message,
            "changes": changes,
        }
        if reload_report is not None:
            payload["hot_reload"] = reload_report
        return payload

    # override=True：软重启会重新装配 bot 侧组件，处理器必须换成新对象上的闭包
    # （旧闭包持有已释放的技能注册表等），否则配置重载会打到死对象上。
    host_facade.commands.register(
        "config.reload",
        "重新加载配置文件并通知所有已订阅 lifecycle 的插件",
        _reload_config,
        override=True,
    )


def build_problem_solver_agent_wiring(
    *,
    config: BotConfigSchema,
    problem_solver_manager: Any,
    provider: Any,
    provider_logger: Any,
    sandbox_service: Any,
    logger_factory: Any,
    vision_provider: Any = None,
    prompt_store: Any = None,
) -> None:
    if problem_solver_manager is None:
        return

    from neobot_app.agents.problem_solver import (
        ProblemSolverAgentConfig,
        build_problem_solver_agent,
    )

    problem_solver_config = ProblemSolverAgentConfig.from_schema(
        getattr(config.agent, "problem_solver", None)
    )
    ps_provider = build_optional_agent_provider(
        config=config,
        agent_name="problem_solver",
        fallback_provider=provider,
        logger=provider_logger,
    )
    if ps_provider is None:
        logger_factory.get_logger("app.problem_solver").warning(
            "problem solver agent 未启用：provider 不可用，跳过装配"
        )
        return
    build_problem_solver_agent(
        ps_provider,
        config=problem_solver_config,
        logger=logger_factory.get_logger("app.problem_solver"),
        manager=problem_solver_manager,
        sandbox_service=sandbox_service,
        vision_provider=vision_provider,
        prompt_store=prompt_store,
    )


def build_reply_orchestrator(
    *,
    adapter: Any,
    prompt_builder: Any,
    provider: Any,
    group_message_queue: Any,
    friend_message_queue: Any,
    config: Any,
    willing_service: Any,
    image_parse_service: Any,
    emoji_service: Any,
    tts_service: Any,
    provider_error_message: str | None,
    debug_recorder: Any,
    context_recorder: Any = None,
    self_sent_uow_factory: Any = None,
    logger: Any,
    drawing_manager: Any,
    scheduled_task_manager: Any,
    problem_solver_manager: Any,
    notification_hub: Any,
    markdown_image_converter: Any,
    reply_block_registry: Any,
    skill_manager: Any,
    balance_checker: Any,
    hook_bus: Any,
    file_server: Any,
    skills_registry: Any = None,
    prompt_store: Any = None,
    flow_registry: Any = None,
    cache_calculator: Any = None,
    credential_manager: Any = None,
    config_update_callback: Any = None,
    sleep_service: Any = None,
    standby_service: Any = None,
    bot_profile: Any = None,
) -> ReplyOrchestrator:
    bind_send = getattr(emoji_service, "bind_send_dependencies", None)
    if callable(bind_send):
        bind_send(adapter, file_server)
    return ReplyOrchestrator(
        adapter=adapter,
        prompt_builder=prompt_builder,
        provider=provider,
        group_message_queue=group_message_queue,
        friend_message_queue=friend_message_queue,
        config=config,
        willing_service=willing_service,
        image_parse_service=image_parse_service,
        emoji_service=emoji_service,
        tts_service=tts_service,
        provider_error_message=provider_error_message,
        debug_recorder=debug_recorder,
        context_recorder=context_recorder,
        self_sent_uow_factory=self_sent_uow_factory,
        logger=logger,
        drawing_manager=drawing_manager,
        scheduled_task_manager=scheduled_task_manager,
        problem_solver_manager=problem_solver_manager,
        notification_hub=notification_hub,
        markdown_image_converter=markdown_image_converter,
        reply_block_registry=reply_block_registry,
        skill_manager=skill_manager,
        balance_checker=balance_checker,
        runtime_events=hook_bus,
        file_server=file_server,
        skills_registry=skills_registry,
        prompt_store=prompt_store,
        flow_registry=flow_registry,
        cache_calculator=cache_calculator,
        credential_manager=credential_manager,
        config_update_callback=config_update_callback,
        sleep_service=sleep_service,
        standby_service=standby_service,
        bot_profile=bot_profile,
    )


def _configure_agno_sessions() -> None:
    """固定回复管线的 Agno 会话库位置（历史归 Agno session，默认 DATA_DIR/agno）。

    路径/开关在装配期确定一次：会话库是进程级的，软重启后同一会话要继续接着上一段
    对话，不能每次装配换一个库。关闭持久化（``NEOBOT_AGNO_SESSIONS=0``）时老行为回归：
    编排器每轮全量注入消息，Agno 不持有历史。
    """
    from neobot_app.reply.agno_adapter.session import configure_session_store

    store = configure_session_store()
    if store.enabled:
        logger.info(f"Agno 会话历史落盘：{store.path}")
    else:
        logger.info("Agno 会话持久化已关闭（NEOBOT_AGNO_SESSIONS）：历史由编排器每轮全量注入")


def build_pipelines_and_app(
    *,
    adapter: Any,
    memory: Any,
    group_message_queue: Any,
    friend_message_queue: Any,
    profile_service: Any,
    willing_service: Any,
    reply_orchestrator: ReplyOrchestrator,
    image_parse_service: Any,
    archive_summary_service: Any,
    config: Any,
    hook_bus: Any,
    reply_block_registry: Any,
    logger_factory: Any,
    chat_stream: Any,
    emoji_service: Any,
    tts_service: Any,
    file_server: Any,
    bot_detector: Any,
    scheduled_task_manager: Any,
    problem_solver_manager: Any,
    sent_history_router: Any = None,
    markdown_image_converter: Any,
    plugin_runtime: Any,
    report_service: Any,
    _engine: Any,
    vision_provider: Any,
    browser_lifecycle_manager: Any,
    browser_instance: Any = None,
    screenshots: "ScreenshotPort | None" = None,
    creator_image_service: Any = None,
    drawing_manager: Any = None,
    background_coros: list | None = None,
    self_heal_manager: Any = None,
    command_service: Any = None,
    credential_manager: Any = None,
    sleep_service: Any = None,
    standby_service: Any = None,
    avatar_store: Any = None,
    owns_plugins: bool = True,
) -> NeoBotApplication:
    inbound_pipeline = InboundPipeline(
        adapter=adapter,
        memory=memory,
        logger=logger_factory.get_logger("app.inbound_pipeline"),
    )

    legacy_event_pipeline = EventPipeline(
        adapter=adapter,
        group_message_queue=group_message_queue,
        friend_message_queue=friend_message_queue,
        profile_service=profile_service,
        willing_service=willing_service,
        reply_orchestrator=reply_orchestrator,
        image_parse_service=image_parse_service,
        inbound_pipeline=inbound_pipeline,
        archive_summary_service=archive_summary_service,
        config=config,
        logger=logger_factory.get_logger("app.event_pipeline"),
        reply_block_registry=reply_block_registry,
        command_service=command_service,
        credential_manager=credential_manager,
        sleep_service=sleep_service,
        standby_service=standby_service,
        avatar_store=avatar_store,
    )

    notice_handler = NoticeHandler(legacy_pipeline=legacy_event_pipeline)
    request_handler = OneBotRequestHandler(
        logger=logger_factory.get_logger("app.onebot_request")
    )
    # 连接事件驱动身份判定；application.start 对「启动后才连上」的情形另有等待任务兜底
    if bot_detector is not None:
        bot_detector.bind(
            config,
            group_queue=group_message_queue,
            friend_queue=friend_message_queue,
        )
    # 统一机器人 QQ 号提供者：业务侧只调 bot_accounts 的函数，不再各自拼
    # self_id/channel/config 回退；软重启每次构建都重新绑定。
    from neobot_app.bot_accounts import bind_bot_accounts

    bind_bot_accounts(config=config, detector=bot_detector)
    # Agno 会话历史落盘位置：默认 <DATA_DIR>/agno/sessions.db，可用
    # NEOBOT_AGNO_SESSIONS / NEOBOT_AGNO_SESSION_DB 关闭或改路径（见 agno_adapter/session.py）。
    # 库表按需建，装配期只固定路径与开关。
    _configure_agno_sessions()
    lifecycle_handler = LifecycleHandler(
        logger=logger_factory.get_logger("app.lifecycle"),
        on_connect=getattr(bot_detector, "resolve_identity", None),
    )

    event_gateway = EventGateway(
        event_source=adapter,
        hook_bus=hook_bus,
        legacy_pipeline=legacy_event_pipeline,
        notice_handler=notice_handler,
        request_handler=request_handler,
        lifecycle_handler=lifecycle_handler,
        logger=logger_factory.get_logger("app.event_gateway"),
        sent_history_router=sent_history_router,
    )

    # 只有「需要等待外部框架连入」的适配器才装配连接探针：内嵌 local 适配器
    # 自带服务，没有连接等待这回事。
    connection_probe = (
        ConnectionReadinessProbe(
            adapter,
            logger=logger_factory.get_logger("app.adapter_readiness"),
            wait_seconds=_CONNECTION_WAIT_SECONDS,
        )
        if getattr(adapter, "requires_connection_wait", False)
        else None
    )

    return NeoBotApplication(
        adapter=adapter,
        chat_stream=chat_stream,
        event_ingress=event_gateway,
        message_pipeline=event_gateway,
        reply_orchestrator=reply_orchestrator,
        emoji_service=emoji_service,
        tts_service=tts_service,
        logger=logger_factory.get_logger("app.runtime"),
        file_server=file_server,
        bot_detector=bot_detector,
        scheduled_task_manager=scheduled_task_manager,
        problem_solver_manager=problem_solver_manager,
        markdown_image_converter=markdown_image_converter,
        plugin_runtime=plugin_runtime,
        report_service=report_service,
        engine=_engine,
        vision_provider=vision_provider,
        archive_summary_service=archive_summary_service,
        browser_lifecycle_manager=browser_lifecycle_manager,
        browser_instance=browser_instance,
        screenshots=screenshots,
        creator_image_service=creator_image_service,
        drawing_manager=drawing_manager,
        background_coros=background_coros,
        self_heal_manager=self_heal_manager,
        connection_probe=connection_probe,
        owns_plugins=owns_plugins,
    )
