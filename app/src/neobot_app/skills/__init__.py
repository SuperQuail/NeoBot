"""Skill 模块注册工厂。"""

from __future__ import annotations

from typing import Any

from neobot_app.agent_tools.review import (
    resolve_reviewer_provider,
    review_settings_from_config,
)
from neobot_app.skills.base import SkillManager
from neobot_app.skills.archive_crud import ArchiveCRUDSkill
from neobot_app.skills.user_profile import UserProfileSkill
from neobot_app.skills.user_identity import UserIdentitySkill
from neobot_app.skills.favorability import FavorabilitySkill
from neobot_app.skills.chat_history import ChatHistorySkill
from neobot_app.skills.group_management import GroupManagementSkill
from neobot_app.skills.onebot_skill import OneBotSkill
from neobot_app.skills.friend_management import FriendManagementSkill
from neobot_app.skills.forward_message import ForwardMessageSkill
from neobot_app.skills.sticker_skill import StickerSkill
from neobot_app.skills.drawing_skill import DrawingSkill
from neobot_app.skills.gallery_skill import GallerySkill
from neobot_app.skills.emoji_management import EmojiManagementSkill
from neobot_app.skills.image_send import ImageSendSkill
from neobot_app.skills.image_pool_skill import ImagePoolSkill
from neobot_app.skills.image_parse_skill import ImageParseSkill
from neobot_app.skills.image_context_skill import ImageContextSkill
from neobot_app.skills.willingness_skill import WillingnessSkill
from neobot_app.skills.reminder_skill import ReminderSkill
from neobot_app.skills.birthday_skill import BirthdaySkill
from neobot_app.skills.cross_chat_skill import CrossChatSkill
from neobot_app.skills.background_trigger import BackgroundTriggerSkill
from neobot_app.skills.adaptive_prompt_skill import AdaptivePromptSkill
from neobot_app.skills.file_storage_skill import FileStorageSkill
from neobot_app.skills.archive_skill import ArchiveSkill
from neobot_app.skills.sandbox_manager_skill import SandboxManagerSkill
from neobot_app.skills.sandbox_maintenance_skill import SandboxMaintenanceSkill
from neobot_app.skills.gift_skill import GiftSkill
from neobot_app.skills.browser_skill import BrowserSkill
from neobot_app.skills.browser_network_skill import BrowserNetworkSkill
from neobot_app.skills.browser_video_skill import BrowserVideoSkill
from neobot_app.skills.balance_skill import BalanceSkill
from neobot_app.skills.balance_guide import balance_query_allowed_hosts
from neobot_app.skills.balance_query_skill import BalanceQuerySkill
from neobot_app.skills.agent_delegation import AgentDelegationSkill
from neobot_app.skills.credential_skill import CredentialSkill
from neobot_app.skills.vision_detect_skill import VisionDetectSkill
from neobot_app.skills.sleep_skill import SleepSkill
from neobot_app.utils.logger import get_module_logger

logger = get_module_logger("app.skills")


# 常驻工具定义的技能：主回复管线几乎每轮都可能直接用到这些能力。
# 其余技能的工具 schema 不再随每一次模型调用发送（全部常驻时实测 2 万 token 以上），
# 改为提示词保留一行摘要 + skills__load_tools 按需加载。
# agent_tools 不常驻：它拆成 agent_tools_files/exec/web/plan/misc 五个按需包，
# 生产实测其 20 个常驻工具 18 小时内只被调用 2 次，却每次调用都占约 8.9K 字符。
DEFAULT_EAGER_TOOL_SKILLS = frozenset(
    {
        "chat_history",
        "drawing",
        "gallery",
        "image_context",
        "image_pool",
        "image_send",
    }
)


def refresh_balance_query_skill(
    *,
    manager: Any,
    config: Any,
    disabled_skills: list[str] | None = None,
    logger: Any = None,
) -> None:
    """配置重载时刷新 balance_query 的注册状态与主机白名单。

    SkillManager 只在启动时构建；重载后如果只刷新 Markdown 文档，工具仍是
    启动快照（新增/修改/删除 hint 都不生效）。这里注销旧的 Python 技能并按
    当前配置重新注册。
    """
    if manager is None:
        return
    try:
        if manager.get("balance_query") is not None:
            manager.unregister("balance_query")
        hosts = balance_query_allowed_hosts(config)
        disabled = {str(item) for item in (disabled_skills or [])}
        if "balance_query" in disabled or not hosts:
            return
        manager.register(BalanceQuerySkill(allowed_hosts=hosts))
    except Exception as exc:  # pragma: no cover - 重载失败只记日志
        if logger is not None:
            logger.warning(f"刷新余额查询技能失败: {exc}")


def _build_outbound_recorder(
    *,
    config: Any,
    group_message_queue: Any,
    friend_message_queue: Any,
    uow_factory: Any,
) -> Any:
    """技能直发用的外发记录器（统一记录入口的宿主；队列缺失时返回 None）。"""
    if group_message_queue is None and friend_message_queue is None:
        return None
    try:
        from neobot_app.message.history_recorder import SentHistoryRecorder

        return SentHistoryRecorder(
            config=config,
            group_queue=group_message_queue,
            friend_queue=friend_message_queue,
            uow_factory=uow_factory,
            logger=logger,
            bot_name=str(
                getattr(getattr(config, "bot", None), "nick_name", "") or "Bot"
            ),
        )
    except Exception:  # pragma: no cover - 构建失败只影响自见性，不影响技能可用
        return None


def build_all_skills(
    *,
    disabled_skills: list[str] | None = None,
    eager_tool_skills: list[str] | None = None,
    config: Any = None,
    adapter: Any = None,
    archive_memory_service: Any = None,
    profile_service: Any = None,
    uow_factory: Any = None,
    emoji_service: Any = None,
    vision_provider: Any = None,
    file_server: Any = None,
    willing_service: Any = None,
    drawing_manager: Any = None,
    scheduled_task_manager: Any = None,
    notification_hub: Any = None,
    markdown_image_converter: Any = None,
    creator_image_service: Any = None,
    group_message_queue: Any = None,
    friend_message_queue: Any = None,
    image_pool: Any = None,

    sandbox_service: Any = None,
    browser_instance: Any = None,
    browser_lifecycle_manager: Any = None,
    problem_solver_manager: Any = None,
    sandbox_maintenance_manager: Any = None,
    temp_cleaner: Any = None,
    balance_checker: Any = None,
    agent_registry: Any = None,
    vision_detect_service: Any = None,
    credential_manager: Any = None,
    sleep_service: Any = None,
    agent_provider: Any = None,
    web_search_config: dict | None = None,
    **kwargs: Any,
) -> SkillManager:
    """创建 SkillManager 并注册所有可用的 Skill。

    Args:
        disabled_skills: 黑名单列表，指定不注册的 skill 名称。
                        空列表或 None 表示全部注册。
        其他参数: 各 skill 所需的依赖注入。
    """
    reviewer_provider: Any = None
    reviewer_resolved = False

    def _reviewer() -> Any:
        """自动审查 provider：按 agent.tools.reviewer_model 解析一次，未配置时用 agent_provider。"""
        nonlocal reviewer_provider, reviewer_resolved
        if not reviewer_resolved:
            reviewer_provider = resolve_reviewer_provider(config, agent_provider, logger=logger)
            reviewer_resolved = True
        return reviewer_provider

    # 所有会真正外发的技能共用同一个「外发记录入口」宿主：技能直发的内容
    # （onebot__call / image_send / 沙箱发文件 / 表情包 / 群管理 / 好友管理）
    # 都写回会话历史，模型下一轮看得到自己发过什么。
    outbound = _build_outbound_recorder(
        config=config,
        group_message_queue=group_message_queue,
        friend_message_queue=friend_message_queue,
        uow_factory=uow_factory,
    )

    mgr = SkillManager(
        eager_tool_skills=(
            DEFAULT_EAGER_TOOL_SKILLS
            if eager_tool_skills is None
            else set(eager_tool_skills)
        )
    )
    disabled = set(disabled_skills or [])

    skills_to_register: list[Any] = []

    if agent_registry is not None and "agents" not in disabled:
        skills_to_register.append(AgentDelegationSkill(agent_registry))

    # ── 风险操作凭据(踢人/退群等) ──
    if "credential" not in disabled and credential_manager is not None:
        skills_to_register.append(CredentialSkill(credential_manager=credential_manager))

    # ── 本地视觉检测(ONNX/YOLO,服务不可用时无工具) ──
    if "vision_detect" not in disabled and vision_detect_service is not None:
        skills_to_register.append(
            VisionDetectSkill(
                service=vision_detect_service,
                adapter=adapter,
                group_message_queue=group_message_queue,
                friend_message_queue=friend_message_queue,
            )
        )

    if "archive_crud" not in disabled:
        archive_cfg = config.agent.archive if config and hasattr(config.agent, "archive") else None
        skills_to_register.append(
            ArchiveCRUDSkill(
                archive_service=archive_memory_service,
                allow_delete=bool(archive_cfg and archive_cfg.allow_delete),
                allowed_tables=(
                    tuple(archive_cfg.allowed_tables) if archive_cfg and archive_cfg.allowed_tables else ()
                ),
                max_chars={
                    "user_profile": (archive_cfg.max_chars if archive_cfg and archive_cfg.max_chars else 300),
                    "group_profile": (
                        archive_cfg.group_profile_max_chars
                        if archive_cfg and archive_cfg.group_profile_max_chars
                        else 1500
                    ),
                },
            )
        )

    # ── 自适应提示词（agent 永久记忆） ──
    if "adaptive_prompt" not in disabled:
        skills_to_register.append(
            AdaptivePromptSkill(
                data_dir=kwargs.get("data_dir"),
                max_chars=(
                    config.agent.memory.adaptive_prompt_max_chars
                    if config and hasattr(config.agent, "memory")
                    else 200
                ),
                enabled=(
                    config.agent.memory.adaptive_prompt_enabled
                    if config and hasattr(config.agent, "memory")
                    else True
                ),
            )
        )

    if "user_profile" not in disabled:
        skills_to_register.append(
            UserProfileSkill(
                profile_service=profile_service,
                adapter=adapter,
                image_parse_provider=vision_provider,
            )
        )

    if "user_identity" not in disabled:
        skills_to_register.append(UserIdentitySkill())

    if "favorability" not in disabled:
        skills_to_register.append(
            FavorabilitySkill(
                profile_service=profile_service,
                max_change=getattr(config.agent.memory, "favorability_max_change", 5) if config and hasattr(config.agent, "memory") else 5,
                min_value=getattr(config.agent.memory, "favorability_min", -1000) if config and hasattr(config.agent, "memory") else -1000,
                max_value=getattr(config.agent.memory, "favorability_max", 1000) if config and hasattr(config.agent, "memory") else 1000,
            )
        )

    if "chat_history" not in disabled:
        skills_to_register.append(ChatHistorySkill(adapter=adapter))

    if "group_management" not in disabled:
        skills_to_register.append(
            GroupManagementSkill(
                adapter=adapter,
                credential_manager=credential_manager,
                outbound=outbound,
                reviewer=_reviewer(),
                auto_review=bool(
                    getattr(getattr(getattr(config, "agent", None), "tools", None), "auto_review", True)
                ),
                review_timeout_seconds=float(
                    getattr(getattr(getattr(config, "agent", None), "tools", None), "review_timeout_seconds", 30.0)
                    or 30.0
                ),
                config=config,
            )
        )

    if "onebot" not in disabled and adapter is not None:
        onebot_cfg = getattr(getattr(config, "agent", None), "onebot", None)
        skills_to_register.append(
            OneBotSkill(
                adapter=adapter,
                credential_manager=credential_manager,
                outbound=outbound,
                reviewer=_reviewer(),
                auto_review=bool(getattr(onebot_cfg, "auto_review", True)),
                review_timeout_seconds=float(
                    getattr(onebot_cfg, "review_timeout_seconds", 30.0) or 30.0
                ),
                review_settings=review_settings_from_config(config),
            )
        )

    if "friend_management" not in disabled:
        skills_to_register.append(
            FriendManagementSkill(adapter=adapter, outbound=outbound)
        )

    if "forward_message" not in disabled:
        skills_to_register.append(
            ForwardMessageSkill(
                adapter=adapter,
                display_threshold=50,
                max_nesting=10,
            )
        )

    if "sticker" not in disabled:
        skills_to_register.append(StickerSkill(emoji_service=emoji_service, file_server=file_server))

    if "drawing" not in disabled:
        skills_to_register.append(
            DrawingSkill(
                drawing_manager=drawing_manager,
                image_service=creator_image_service,
                vision_provider=vision_provider,
                enable_image_inspect=(
                    bool(config.agent.creator.image_inspect_enabled)
                    if config and hasattr(config.agent, "creator")
                    else False
                ),
            )
        )

    if "gallery" not in disabled:
        skills_to_register.append(
            GallerySkill(
                creator_image_service=creator_image_service,
                uow_factory=uow_factory,
                vision_provider=vision_provider,
                file_server=file_server,
                adapter=adapter,
            )
        )

    if "emoji_management" not in disabled:
        skills_to_register.append(
            EmojiManagementSkill(
                emoji_service=emoji_service,
                adapter=adapter,
                group_message_queue=group_message_queue,
                friend_message_queue=friend_message_queue,
            )
        )

    if "image_pool" not in disabled and image_pool is not None:
        skills_to_register.append(
            ImagePoolSkill(
                image_pool=image_pool,
                creator_image_service=creator_image_service,
            )
        )

    if "image_send" not in disabled:
        skills_to_register.append(
            ImageSendSkill(
                adapter=adapter,
                file_server=file_server,
                image_pool=image_pool,
                outbound=outbound,
            )
        )

    # Always registered independently of vision_provider; reply filters this
    # native-context tool dynamically using its selected provider.native_vision.
    if "image_context" not in disabled:
        skills_to_register.append(
            ImageContextSkill(
                adapter=adapter,
                group_message_queue=group_message_queue,
                friend_message_queue=friend_message_queue,
                image_pool=image_pool,
                creator_image_service=creator_image_service,
                emoji_service=emoji_service,
            )
        )

    if "image_parse" not in disabled:
        skills_to_register.append(
            ImageParseSkill(
                vision_provider=vision_provider,
                adapter=adapter,
                group_message_queue=group_message_queue,
                friend_message_queue=friend_message_queue,
            )
        )

    if "willingness" not in disabled:
        skills_to_register.append(WillingnessSkill(willing_service=willing_service))

    # ── 睡眠管理(Bot 自己开始睡觉/醒来;sleep_service 未注入时不注册) ──
    if "sleep" not in disabled and sleep_service is not None:
        skills_to_register.append(SleepSkill(sleep_service=sleep_service))

    if "reminder" not in disabled:
        skills_to_register.append(
            ReminderSkill(uow_factory=uow_factory, config=config)
        )

    if "birthday" not in disabled:
        skills_to_register.append(BirthdaySkill(uow_factory=uow_factory, config=config))

    if "cross_chat" not in disabled:
        skills_to_register.append(
            CrossChatSkill(
                config=config,
                adapter=adapter,
                group_message_queue=group_message_queue,
                friend_message_queue=friend_message_queue,
                notification_hub=notification_hub,
                archive_memory_service=archive_memory_service,
                uow_factory=uow_factory,
            )
        )

    if "background_trigger" not in disabled:
        skills_to_register.append(
            BackgroundTriggerSkill(manager=problem_solver_manager, config=config)
        )

    # ── Phase 3: 文件存储管理（持久化文件索引和 TODO） ──
    if "file_storage" not in disabled and sandbox_service is not None:
        skills_to_register.append(
            FileStorageSkill(sandbox_service=sandbox_service)
        )

    if "archive" not in disabled and sandbox_service is not None:
        skills_to_register.append(
            ArchiveSkill(sandbox_service=sandbox_service)
        )

    # ── Phase 3: 沙箱维护管理 ──
    if "sandbox_maintenance" not in disabled and sandbox_maintenance_manager is not None:
        skills_to_register.append(
            SandboxMaintenanceSkill(
                maintenance_manager=sandbox_maintenance_manager,
                sandbox_service=sandbox_service,
                temp_cleaner=temp_cleaner,
            )
        )

    # ── Phase 3: 礼物管理 ──
    if "gift" not in disabled and sandbox_service is not None:
        skills_to_register.append(
            GiftSkill(
                sandbox_service=sandbox_service,
                scheduled_task_manager=scheduled_task_manager,
                notification_hub=notification_hub,
            )
        )

    # ── Phase 3: 沙箱管理器 ──
    if "sandbox_manager" not in disabled and sandbox_service is not None:
        skills_to_register.append(
            SandboxManagerSkill(
                sandbox_service=sandbox_service,
                credential_manager=credential_manager,
                reviewer=agent_provider,
                config=config,
                auto_review=bool(
                    getattr(getattr(getattr(config, "agent", None), "tools", None), "auto_review", True)
                ),
                review_timeout_seconds=float(
                    getattr(getattr(getattr(config, "agent", None), "tools", None), "review_timeout_seconds", 30.0)
                    or 30.0
                ),
                admin_self_authorize=bool(
                    getattr(getattr(getattr(config, "agent", None), "tools", None), "admin_self_authorize", False)
                ),
                admin_self_authorize_chats=getattr(
                    getattr(getattr(config, "agent", None), "tools", None), "admin_self_authorize_chats", None
                ),
                adapter=adapter,
                file_server=file_server,
                outbound=outbound,
                hold_max_minutes=(
                    config.agent.sandbox.temp_hold_max_minutes
                    if config and hasattr(config.agent, "sandbox")
                    else 120
                ),
            )
        )

    # ── Phase 3: 浏览器 Skills（browser_instance 为 None 时不注册） ──
    if "browser" not in disabled and browser_instance is not None:
        skills_to_register.append(
            BrowserSkill(
                browser_instance=browser_instance,
                lifecycle_manager=browser_lifecycle_manager,
                sandbox_service=sandbox_service,
            )
        )
    if "browser_network" not in disabled and browser_instance is not None:
        skills_to_register.append(
            BrowserNetworkSkill(
                browser_instance=browser_instance,
                lifecycle_manager=browser_lifecycle_manager,
            )
        )
    if "browser_video" not in disabled and browser_instance is not None:
        skills_to_register.append(
            BrowserVideoSkill(
                browser_instance=browser_instance,
                sandbox_service=sandbox_service,
                lifecycle_manager=browser_lifecycle_manager,
            )
        )

    # ── 余额查询辅助（按 config 中每个模型的 balance_query_hint 发请求） ──
    # 只有用户配置了含可解析 URL 的 hint 才注册：没有 hint 时技能不该出现在
    # 提示词索引/工具包里，也不该生成 balance-query 文档（issue #379）。
    balance_query_hosts = balance_query_allowed_hosts(config)
    if "balance_query" not in disabled and balance_query_hosts:
        skills_to_register.append(BalanceQuerySkill(allowed_hosts=balance_query_hosts))

    # ── DeepSeek 余额查询（仅当 BalanceChecker 已启用时注册） ──
    if "deepseek_balance" not in disabled and balance_checker is not None:
        if hasattr(balance_checker, "is_enabled") and balance_checker.is_enabled:
            skills_to_register.append(
                BalanceSkill(balance_checker=balance_checker)
            )

    for skill in skills_to_register:
        mgr.register(skill)

    tools_config = getattr(getattr(config, "agent", None), "tools", None)
    if (sandbox_service is not None and "agent_tools" not in disabled
            and getattr(tools_config, "enabled", True)):
        from pathlib import Path
        from neobot_app.agent_tools.runtime import AgentToolRuntime
        from neobot_app.agent_tools.web import (
            build_deepseek_web_tools,
            build_free_web_tools,
        )
        from neobot_app.skills.agent_tools_skill import AgentToolsSkill
        runtime = AgentToolRuntime(
            sandbox_service, state_dir=Path(kwargs.get("data_dir", ".")) / "agent_tools",
            credential_manager=credential_manager, provider=agent_provider,
            vision_provider=vision_provider, skill_manager=mgr, notification_hub=notification_hub,
            config=tools_config, web_search_config=web_search_config,
            web_tools=build_deepseek_web_tools(config),
            free_web_tools=build_free_web_tools(config),
        )
        owner = AgentToolsSkill(runtime)
        mgr.register(owner)
        # 主 Agent 的按需工具包：共享同一 runtime 与执行入口，工具名保持 agent_tools__<leaf>。
        from neobot_app.skills.agent_tools_packages import build_agent_tool_packages

        for package in build_agent_tool_packages(owner):
            mgr.register(package)
        if problem_solver_manager is not None:
            problem_solver_manager.set_tool_runtime(runtime)

    return mgr
