"""配置迁移"""

import re
from typing import Any

from neobot_app.config.loader import Config


@Config.migration(from_version="0.1.0", to_version="0.2.0")
def migrate_v1_to_v2(old: dict) -> dict:
    """迁移 0.1.0 -> 0.2.0 示例"""
    new: dict[str, Any] = {}

    # 迁移版本号
    new["version"] = "0.2.0"

    # 示例：如果旧版本有 secret_key，迁移到 app.secret_key
    if "secret_key" in old:
        if "app" not in new:
            new["app"] = {}
        new["app"]["secret_key"] = old["secret_key"]

    # 保留其他配置
    for key, value in old.items():
        if key not in ["secret_key", "version"]:
            new[key] = value

    return new


# 提示词系统重构:提示词模板从 config.toml 迁移到独立的提示词文件
# (data/prompts/ 目录,默认+自定义),config.toml 中不再保留提示词键。
# 已自定义过提示词的用户,可在升级后从 config_backup/ 中找回旧值,
# 并手动迁移到 data/prompts/custom/prompts.toml。
_PROMPT_KEYS = frozenset({
    "group_prompt_template",
    "friend_prompt_template",
    "long_reply_fallback_template",
    "group_chat_resume_prompt_template",
})


@Config.migration(from_version="0.3.0", to_version="0.4.0")
def migrate_v3_to_v4(old: dict) -> dict:
    """迁移 0.3.0 -> 0.4.0:清理 config.toml 中的提示词键(已迁移到独立文件)。"""
    new: dict[str, Any] = {"version": "0.4.0"}

    chat = old.get("chat")
    if isinstance(chat, dict):
        chat = {k: v for k, v in chat.items() if k not in _PROMPT_KEYS}
        if chat:
            new["chat"] = chat

    for key, value in old.items():
        if key in ("version", "chat"):
            continue
        new[key] = value

    return new


_LEGACY_ROLE_FIELDS = (
    "primary_chat_model",
    "agent_model_1",
    "agent_model_2",
    "agent_model_3",
    "vision_model",
    "tts_model",
)

_LEGACY_ROLE_DESCRIPTIONS = {
    "primary_chat_model": "主对话模型（Agent模型编号0）",
    "agent_model_1": "Agent模型编号1",
    "agent_model_2": "Agent模型编号2",
    "agent_model_3": "Agent模型编号3",
    "vision_model": "图像识别模型",
    "tts_model": "语音模型",
}


def _default_model_library_map() -> dict[str, dict[str, Any]]:
    """默认模型库：引用名 -> 条目字典（迁移时用于补齐旧配置缺失的角色）。"""
    from dataclasses import asdict

    from neobot_app.config.schemas.bot import _default_model_library

    return {item.model_ref: asdict(item) for item in _default_model_library()}


def _default_role_assignments() -> dict[str, str]:
    """默认调用方引用：角色 -> 默认模型条目引用名。"""
    from neobot_app.config.schemas.bot import ModelAssignments

    return dict(ModelAssignments().items())


def _slug_key(raw: str, fallback: str) -> str:
    text = re.sub(r"[^A-Za-z0-9_.-]+", "-", str(raw or "").strip()).strip("-.")
    return (text or fallback)[:64]


@Config.migration(from_version="0.5.0", to_version="0.6.0")
def migrate_v5_to_v6(old: dict) -> dict:
    """迁移 0.5.0 -> 0.6.0：模型改为「模型库 + 调用方引用 key」。

    - 旧的内联角色配置（primary_chat_model/agent_model_*/vision_model/tts_model/
      creator_image_models）搬进 [[models.registry]]，key 由模型名自动生成；
    - [models.assignments] 记录各调用方引用的 key。
    """
    new: dict[str, Any] = {"version": "0.6.0"}
    for key, value in old.items():
        if key in ("version", "models"):
            continue
        new[key] = value

    legacy_models = old.get("models")
    if not isinstance(legacy_models, dict):
        return new

    library: list[dict[str, Any]] = []
    used_keys: set[str] = set()

    def add_entry(entry: dict[str, Any], fallback_key: str) -> str:
        base = _slug_key(str(entry.get("model_name") or ""), fallback_key)
        key = base
        counter = 2
        while key in used_keys:
            key = f"{base}-{counter}"[:64]
            counter += 1
        used_keys.add(key)
        migrated = {name: value for name, value in entry.items() if name != "key"}
        migrated["key"] = key
        migrated.setdefault("description", _LEGACY_ROLE_DESCRIPTIONS.get(fallback_key, fallback_key))
        library.append(migrated)
        return key

    assignments: dict[str, Any] = {}
    for role in _LEGACY_ROLE_FIELDS:
        entry = legacy_models.get(role)
        if isinstance(entry, dict):
            assignments[role] = add_entry(entry, role)

    legacy_images = legacy_models.get("creator_image_models")
    if isinstance(legacy_images, list):
        image_keys = [
            add_entry(entry, f"image-{index + 1}")
            for index, entry in enumerate(legacy_images)
            if isinstance(entry, dict)
        ]
        if image_keys:
            assignments["creator_image_models"] = image_keys

    # 旧配置可能只写了部分角色：把未出现的角色补回默认模型库条目，
    # 否则 [models.assignments] 的默认值会引用到不存在的 key。
    defaults = _default_model_library_map()
    for role, key in _default_role_assignments().items():
        if role in assignments or key in used_keys:
            continue
        default_entry = defaults.get(key)
        if default_entry is None:
            continue
        used_keys.add(key)
        library.append(dict(default_entry))
        assignments[role] = key

    migrated_models: dict[str, Any] = {}
    if library:
        migrated_models["registry"] = library
    if assignments:
        migrated_models["assignments"] = assignments
    # 保留无法识别的其它模型字段，避免误删用户自定义内容
    for name, value in legacy_models.items():
        if name in _LEGACY_ROLE_FIELDS or name in ("creator_image_models", "registry", "assignments"):
            continue
        migrated_models[name] = value
    if migrated_models:
        new["models"] = migrated_models
    return new


@Config.migration(from_version="0.4.0", to_version="0.5.0")
def migrate_v4_to_v5(old: dict) -> dict:
    """迁移 0.4.0 -> 0.5.0。

    - [console] 双控制台合并为官方 dashboard 插件：面板设置不再写在本体配置里，
      由 plugin_config_migration 在加载配置前搬进插件数据目录，这里只丢弃旧分区。
    - [models.creator_image_model] -> [[models.creator_image_models]]：
      生图模型改为列表，允许配置多个模型/供应商。
    """
    new: dict[str, Any] = {"version": "0.5.0"}

    for key, value in old.items():
        if key in ("version", "console", "models"):
            continue
        new[key] = value

    models = old.get("models")
    if isinstance(models, dict):
        migrated_models = {
            key: value for key, value in models.items() if key != "creator_image_model"
        }
        legacy_image_model = models.get("creator_image_model")
        if isinstance(legacy_image_model, dict):
            migrated_models["creator_image_models"] = [legacy_image_model]
        new["models"] = migrated_models

    return new


#: 旧的默认对话模型 key -> 新 key。这些 key 一开始由 model_name 自动生成，当时
#: DeepSeek 侧确实叫 deepseek-v4-*；后来 model_name 换成真实模型名 deepseek-flash，
#: key 没跟着改，于是留下一个既不对应任何模型、又让人误以为在跑另一个模型的空壳前缀。
#: 映射是**无条件**的：key 只是「调用方引用名」，改写它不动用户的 provider/model_name/
#: 参数，所以即便用户改过这些旧 key 条目，改名后依然指向同一个模型，不会丢配置。
_LEGACY_DEFAULT_MODEL_KEYS: dict[str, str] = {
    "deepseek-v4-pro": "deepseek-flash-max",
    "deepseek-v4-flash-max": "deepseek-flash-max",
    "deepseek-v4-flash-high": "deepseek-flash-high",
    "deepseek-v4-flash-off": "deepseek-flash-off",
}


@Config.migration(from_version="0.6.0", to_version="0.7.0")
def migrate_v6_to_v7(old: dict) -> dict:
    """迁移 0.6.0 -> 0.7.0：默认对话模型 key 与真实模型名对齐。

    - [[models.registry]] 里旧的 deepseek-v4-* key 改名为 deepseek-flash*；
      已停用的 pro 条目并入 flash（两者本来就是同一模型名 + 同一 max 推理强度）。
    - [models.assignments] 里引用旧 key 的角色同步改指新 key，避免出现
      「引用了模型库里不存在的 key」而让整条角色降级。
    """
    new: dict[str, Any] = {"version": "0.7.0"}
    for key, value in old.items():
        if key in ("version", "models"):
            continue
        new[key] = value

    models = old.get("models")
    if not isinstance(models, dict):
        return new

    migrated_models: dict[str, Any] = {}
    for name, value in models.items():
        if name not in ("registry", "assignments"):
            migrated_models[name] = value

    registry = models.get("registry")
    renamed: dict[str, str] = {}
    seen_refs: set[str] = set()
    migrated_registry: list[Any] = []
    if isinstance(registry, list):
        for entry in registry:
            if not isinstance(entry, dict):
                migrated_registry.append(entry)
                continue
            # 旧写法 key/description -> 新写法 model_ref/display_name。
            # 两者都是纯改名：provider / model_name / 参数原样保留。
            entry = dict(entry)
            current = str(entry.pop("key", "") or entry.get("model_ref") or "").strip()
            if "description" in entry and "display_name" not in entry:
                entry["display_name"] = entry.pop("description")
            target = _LEGACY_DEFAULT_MODEL_KEYS.get(current)
            if target is not None:
                # pro 与 flash-max 同为 model_name=deepseek-flash + max 推理，指向同一
                # 新引用名；去重后只留一条，否则模型库里会出现两个同模型条目。
                if target in seen_refs:
                    renamed[current] = target
                    continue
                entry["model_ref"] = target
                renamed[current] = target
            else:
                entry["model_ref"] = current
            ref_now = str(entry.get("model_ref") or "").strip()
            if ref_now in seen_refs:
                continue
            if ref_now:
                seen_refs.add(ref_now)
            migrated_registry.append(entry)
    if migrated_registry:
        migrated_models["registry"] = migrated_registry

    assignments = models.get("assignments")
    if isinstance(assignments, dict):
        migrated_assignments: dict[str, Any] = {}
        for role, value in assignments.items():
            if isinstance(value, list):
                migrated_assignments[role] = [
                    renamed.get(str(item).strip(), item) for item in value
                ]
            else:
                text = str(value or "").strip()
                migrated_assignments[role] = renamed.get(text, value)
        migrated_models["assignments"] = migrated_assignments

    if migrated_models:
        new["models"] = migrated_models
    return new


#: 与面板 ROLE_MODEL_TYPES 一致；迁移里不 import 面板模块，避免把 aiohttp 拉进配置层。
_ROLE_MODEL_TYPES_V8: dict[str, str] = {
    "primary_chat_model": "chat",
    "agent_model_1": "chat",
    "agent_model_2": "chat",
    "agent_model_3": "chat",
    "vision_model": "vision",
    "tts_model": "tts",
    "creator_image_models": "image",
}


@Config.migration(from_version="0.7.0", to_version="0.8.0")
def migrate_v7_to_v8(old: dict) -> dict:
    """迁移 0.7.0 -> 0.8.0：按分配角色推断模型条目的 model_type。

    仅当条目类型缺失/为 chat、且引用它的角色全部是非 chat 类型且类型一致时推断；
    混合角色、显式非 chat、未被引用的条目都不动。
    """
    new: dict[str, Any] = {"version": "0.8.0"}
    for key, value in old.items():
        if key in ("version", "models"):
            continue
        new[key] = value

    models = old.get("models")
    if not isinstance(models, dict):
        return new

    registry = models.get("registry")
    assignments = models.get("assignments")
    if not isinstance(registry, list) or not isinstance(assignments, dict):
        new["models"] = models
        return new

    role_types: dict[str, str] = {}
    for role, value in assignments.items():
        refs = value if isinstance(value, list) else [value]
        for ref in refs:
            text = str(ref or "").strip()
            if text:
                role_types.setdefault(text, set()).add(
                    _ROLE_MODEL_TYPES_V8.get(str(role), "chat")
                )

    migrated: list[Any] = []
    changed = False
    for entry in registry:
        if not isinstance(entry, dict):
            migrated.append(entry)
            continue
        item = dict(entry)
        ref = str(item.get("model_ref") or "").strip()
        current = str(item.get("model_type") or "").strip().lower()
        if ref and (not current or current == "chat"):
            types = role_types.get(ref, set())
            if len(types) == 1 and "chat" not in types:
                item["model_type"] = next(iter(types))
                changed = True
        migrated.append(item)

    new_models = {k: v for k, v in models.items() if k not in ("registry", "assignments")}
    if changed:
        new_models["registry"] = migrated
    else:
        new_models["registry"] = registry
    new_models["assignments"] = assignments
    new["models"] = new_models
    return new


#: 旧 settings.deepseek_reasoning_effort -> 顶层 reasoning_effort。**冻结的历史映射**：
#: 描述旧版本升级时需要保留的语义（low/medium->high，xhigh->max），不随运行时映射表
#: （neobot_chat.reasoning）更新——跟着改会让从 0.8 直升的用户档位突然变弱。
#: none/minimal 在旧字段里本来就无效，迁移时跳过，避免把「关闭推理」的语义搬成 high。
_LEGACY_EFFORT_TO_TOP_LEVEL: dict[str, str] = {
    "low": "high",
    "medium": "high",
    "high": "high",
    "xhigh": "max",
    "max": "max",
}

#: 旧思考开关里「明确关闭」的写法（历史配置可能是 bool，也可能是 enabled/disabled、true/false）
_THINKING_DISABLED_VALUES = frozenset({"disabled", "disable", "false", "off", "no", "0"})


def _thinking_is_disabled(settings: dict[str, Any]) -> bool:
    value = settings.get("deepseek_thinking_mode")
    if isinstance(value, bool):
        return value is False
    if isinstance(value, int):  # 手写 TOML 可能用 0/1 表示开关
        return value == 0
    return str(value or "").strip().casefold() in _THINKING_DISABLED_VALUES


def _is_image_or_tts(entry: dict[str, Any]) -> bool:
    from neobot_app.config.schemas.bot import normalize_model_type

    return normalize_model_type(entry.get("model_type", "chat")) in {"image", "tts"}


#: DeepSeek 官方 provider 的历史写法（与 neobot_chat._normalize_provider_kind 同判据）
_DEEPSEEK_PROVIDER_NAMES = frozenset({"deepseek", "deepseek_offical", "deepseek_official"})


def _is_deepseek_provider(entry: dict[str, Any]) -> bool:
    """旧 settings.deepseek_reasoning_effort 只有 DeepSeek provider 会真正使用。

    旧版程序给**每个**模型都写了这个字段（dataclass 默认值），所以迁移不能只看字段
    存在与否——否则 OpenAI / Anthropic / 硅基流动条目会凭空多出一个会改变请求体的
    顶层推理强度。
    """
    value = str(entry.get("provider") or "").strip().casefold().replace("-", "_")
    return value in _DEEPSEEK_PROVIDER_NAMES


@Config.migration(from_version="0.8.0", to_version="0.9.0")
def migrate_v8_to_v9(old: dict) -> dict:
    """迁移 0.8.0 -> 0.9.0：旧 DeepSeek 思考强度搬到模型库顶层 reasoning_effort。

    顶层字段是面板里可见、可编辑的主入口；旧 settings.deepseek_reasoning_effort 原样保留
    （provider 仍兼容），只是不再作为首选入口 —— 升级不会让用户丢掉已有设置。

    「思考已关」和「生图 / TTS 模型」不搬：这些条目上顶层值不会生效，搬过去只会让面板
    显示一个假的推理强度或在启动时刷无意义告警。
    """
    new: dict[str, Any] = {"version": "0.9.0"}
    for key, value in old.items():
        if key in ("version", "models"):
            continue
        new[key] = value

    models = old.get("models")
    if models is None:
        return new
    if not isinstance(models, dict):
        # 形态不可识别：原样保留，迁移只负责能看懂的部分
        new["models"] = models
        return new

    registry = models.get("registry")
    if not isinstance(registry, list):
        new["models"] = models
        return new

    migrated: list[Any] = []
    for entry in registry:
        if not isinstance(entry, dict):
            migrated.append(entry)
            continue
        item = dict(entry)
        settings = item.get("settings")
        # 只有 DeepSeek 条目会真正使用旧思考强度；思考已关（出厂 deepseek-flash-off
        # 就是这种）搬过去只会显示一个不生效的「推理 high」；生图 / TTS 模型搬过去只会
        # 在加载时刷无意义告警。都跳过，旧键不动。
        if (
            not str(item.get("reasoning_effort") or "").strip()
            and _is_deepseek_provider(item)
            and not _is_image_or_tts(item)
            and isinstance(settings, dict)
            and not _thinking_is_disabled(settings)
        ):
            legacy = str(settings.get("deepseek_reasoning_effort") or "").strip().casefold()
            effort = _LEGACY_EFFORT_TO_TOP_LEVEL.get(legacy)
            if effort is not None:
                item["reasoning_effort"] = effort
        migrated.append(item)

    # registry 之外的 models 字段（assignments / 其它自定义段）一律原样保留
    new_models = {name: value for name, value in models.items() if name != "registry"}
    new_models["registry"] = migrated
    new["models"] = new_models
    return new


#: 旧配置里的布尔写法（手写配置可能是 bool / 0/1 / "false" 等）。
_LEGACY_TRUE_TEXTS = frozenset({"true", "1", "yes", "on", "enabled", "enable", "是", "开启"})
_LEGACY_FALSE_TEXTS = frozenset({"false", "0", "no", "off", "disabled", "disable", "unable", "否", "关闭"})


def _legacy_bool(value: Any, default: bool = True) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value or "").strip().casefold()
    if text in _LEGACY_FALSE_TEXTS:
        return False
    if text in _LEGACY_TRUE_TEXTS:
        return True
    return default


@Config.migration(from_version="0.9.0", to_version="0.10.0")
def migrate_v9_to_v10(old: dict) -> dict:
    """迁移 0.9.0 -> 0.10.0：chat.gentle_language_enabled 搬到 [prompt_optimizations]。

    旧字段在升级后删除；true/false 原样搬进新分区的 gentle_language（其余子块
    由 schema 默认值 true 补齐），带旧配置的部署升级后行为保持一致。
    """
    new: dict[str, Any] = {"version": "0.10.0"}
    for key, value in old.items():
        if key in ("version", "chat", "prompt_optimizations"):
            continue
        new[key] = value

    legacy_section = old.get("prompt_optimizations")
    section = dict(legacy_section) if isinstance(legacy_section, dict) else None

    chat = old.get("chat")
    if isinstance(chat, dict):
        migrated_chat = dict(chat)
        legacy = migrated_chat.pop("gentle_language_enabled", None)
        if legacy is not None:
            if section is None:
                section = {}
            section.setdefault("gentle_language", _legacy_bool(legacy))
    else:
        migrated_chat = chat
    if migrated_chat is not None:
        new["chat"] = migrated_chat
    if section is not None:
        new["prompt_optimizations"] = section
    return new

@Config.migration(from_version="0.10.0", to_version="0.11.0")
def migrate_v10_to_v11(old: dict) -> dict:
    """迁移 0.10.0 -> 0.11.0：通道模式默认值语义变化。

    老配置升级上来默认保持 onebot（历史只支持 onebot/local）；新部署由 schema
    默认值 official 决定。显式选择过 official/dual/local 的配置原样保留。
    """
    new: dict[str, Any] = dict(old)
    new["version"] = "0.11.0"
    adapter = old.get("adapter")
    migrated = dict(adapter) if isinstance(adapter, dict) else {}
    if not migrated.get("mode"):
        migrated["mode"] = "onebot"
    new["adapter"] = migrated
    return new


@Config.migration(from_version="0.11.0", to_version="0.11.1")
def migrate_v110_to_v111(old: dict) -> dict:
    """迁移 0.11.0 -> 0.11.1：官方开放平台默认开发者写入超管配置默认值。

    第一个真实用户就是创建机器人时的号主；不再把 9000000000001 硬编码在权限
    判定里，而是作为 chat.admin_accounts 的默认值写进配置，便于部署者查看/修改。
    """
    new: dict[str, Any] = dict(old)
    new["version"] = "0.11.1"
    chat = old.get("chat")
    migrated = dict(chat) if isinstance(chat, dict) else {}
    admins = migrated.get("admin_accounts")
    admins = [str(item) for item in admins] if isinstance(admins, list) else []
    if "9000000000001" not in admins:
        admins.insert(0, "9000000000001")
    migrated["admin_accounts"] = admins
    new["chat"] = migrated
    return new


@Config.migration(from_version="0.11.1", to_version="0.11.2")
def migrate_v111_to_v112(old: dict) -> dict:
    """迁移 0.11.1 -> 0.11.2：移除 qq_markdown（普通文本固定纯文本，Markdown 走显式工具）。"""
    new: dict[str, Any] = dict(old)
    new["version"] = "0.11.2"
    adapter = old.get("adapter")
    migrated = dict(adapter) if isinstance(adapter, dict) else {}
    migrated.pop("qq_markdown", None)
    new["adapter"] = migrated
    return new


@Config.migration(from_version="0.11.2", to_version="0.11.3")
def migrate_v112_to_v113(old: dict) -> dict:
    """迁移 0.11.2 -> 0.11.3：移除自动写入的开发者默认管理员。

    超管必须由部署者显式配置；之前 0.11.1 迁移自动加的 9000000000001 一并移除。
    """
    new: dict[str, Any] = dict(old)
    new["version"] = "0.11.3"
    chat = old.get("chat")
    migrated = dict(chat) if isinstance(chat, dict) else {}
    admins = migrated.get("admin_accounts")
    if isinstance(admins, list):
        migrated["admin_accounts"] = [
            str(item) for item in admins if str(item) != "9000000000001"
        ]
    new["chat"] = migrated
    return new


@Config.migration(from_version="0.11.3", to_version="0.11.4")
def migrate_v113_to_v114(old: dict) -> dict:
    """迁移原生视觉配置名，保留旧图片数量值并补齐新的总图阈值。"""
    new: dict[str, Any] = dict(old)
    new["version"] = "0.11.4"
    chat = old.get("chat")
    migrated = dict(chat) if isinstance(chat, dict) else {}
    if "native_vision_total_image_threshold" not in migrated:
        migrated["native_vision_total_image_threshold"] = migrated.get(
            "native_vision_default_image_count", 10
        )
    migrated.pop("native_vision_default_image_count", None)
    new["chat"] = migrated
    return new


#: 已被 Magpie 托管淘汰、需要从模型条目 settings 里删除的旧键（spec(4) Part B 的其余部分）。
#: 顺序即报错时的展示顺序，仅用于文档化；迁移一律无条件删除。
_LEGACY_MODEL_SETTING_KEYS: tuple[str, ...] = (
    "deepseek_thinking_mode",
    "deepseek_reasoning_effort",
    "deepseek_random_thinking_probability",
    "enabled_params",
    "extra_body",
)


@Config.migration(from_version="0.11.4", to_version="0.11.5")
def migrate_v114_to_v115(old: dict) -> dict:
    """迁移 0.11.4 -> 0.11.5：删除已被 Magpie 托管淘汰的模型思考 / 参数门禁配置。

    两件事：

    1. 旧 ``settings.deepseek_reasoning_effort`` 上次迁移（0.8->0.9）只是"搬到顶层、
       旧键保留"，这次彻底删掉旧键 —— 所以删之前必须再搬一次，否则只升到 0.9/0.10
       就再没升级的部署会丢掉推理强度。判据与 0.8->0.9 完全一致（复用
       ``_LEGACY_EFFORT_TO_TOP_LEVEL`` / ``_thinking_is_disabled`` / provider 与
       模型类型判断），只有**顶层留空**、DeepSeek 系、非生图 / TTS、且思考未关闭的
       条目才补写顶层值；
    2. 无条件删除 ``deepseek_thinking_mode`` / ``deepseek_reasoning_effort`` /
       ``deepseek_random_thinking_probability`` / ``enabled_params`` / ``extra_body``
       五个 settings 键：运行期配置 schema 已没有这些字段，留在文件里就是"配了却不
       生效"，还会让面板整份保存时被当作未知配置项拦下。

    其它字段（含 refresh 后 Magpie 侧写入的条目）一律原样保留。
    """
    new: dict[str, Any] = dict(old)
    new["version"] = "0.11.5"

    models = old.get("models")
    if models is None:
        return new
    if not isinstance(models, dict):
        # 形态不可识别：原样保留，迁移只负责能看懂的部分
        new["models"] = models
        return new

    registry = models.get("registry")
    if not isinstance(registry, list):
        new["models"] = models
        return new

    migrated: list[Any] = []
    for entry in registry:
        if not isinstance(entry, dict):
            migrated.append(entry)
            continue
        item = dict(entry)
        settings = item.get("settings")
        if not isinstance(settings, dict):
            migrated.append(item)
            continue

        # (a) 先搬：上一步迁移保留的旧键是这次删除前唯一的推理强度来源
        if (
            not str(item.get("reasoning_effort") or "").strip()
            and _is_deepseek_provider(item)
            and not _is_image_or_tts(item)
            and not _thinking_is_disabled(settings)
        ):
            legacy = str(settings.get("deepseek_reasoning_effort") or "").strip().casefold()
            effort = _LEGACY_EFFORT_TO_TOP_LEVEL.get(legacy)
            if effort is not None:
                item["reasoning_effort"] = effort

        # (b) 再删：这些键已无运行期读者
        item["settings"] = {
            name: value
            for name, value in settings.items()
            if name not in _LEGACY_MODEL_SETTING_KEYS
        }
        migrated.append(item)

    # registry 之外的 models 字段（assignments / 其它自定义段）一律原样保留
    new_models = {name: value for name, value in models.items() if name != "registry"}
    new_models["registry"] = migrated
    new["models"] = new_models
    return new


@Config.migration(from_version="0.11.5", to_version="0.11.6")
def migrate_v115_to_v116(old: dict) -> dict:
    """迁移 0.11.5 -> 0.11.6：清理对 Magpie 托管条目无意义的模型字段。

    三件事（规则与面板保存共用 ``config/model_prune.py``，不各写一份）：

    1. **只对 Magpie 条目**（``is_magpie_entry``：provider / ``@magpie`` 标记 / 回环
       网关地址，任一成立）删除 ``use_system_proxy``（加载期已强制关闭，配了也不
       生效）与 ``balance_query_hint``（上游 Key 在网关进程里，余额查询必然失败），
       以及 ``billing_script`` 留空时的 ``billing_config``（没有脚本时纯噪音）。
       原生供应商条目的这两个值时真开关，一律原样保留；
    2. **所有条目**删除 ``pricing.billing_metric``：schema 已没有这个字段，全仓也没有
       任何读者 —— 留在文件里会让面板整份保存被「未知配置项」拦下；
    3. 被删的非空值写进 ``<数据目录>/config_backup/model_prune_0.11.6.json``（回滚
       与审计用）。迁移幂等：再跑一次没有可删内容，就不写快照。

    ``models`` / ``registry`` 形态不可识别、条目不是 dict 时原样保留（只做能看懂的
    部分），与其它迁移一致。
    """
    from neobot_app.config.model_prune import prune_config, record_prune_snapshot

    new: dict[str, Any] = dict(old)
    new["version"] = "0.11.6"

    models = old.get("models")
    if not isinstance(models, dict) or not isinstance(models.get("registry"), list):
        # 形态不可识别：原样保留（models 缺失 / 不是表 / registry 不是数组）
        if models is not None:
            new["models"] = models
        return new

    pruned, report = prune_config(old)
    new["models"] = pruned["models"] if isinstance(pruned, dict) else models
    if not report:
        return new

    snapshot = record_prune_snapshot("0.11.6", report)
    try:
        from neobot_app.utils.logger import get_module_logger

        logger = get_module_logger("config_migration")
        for item in report:
            logger.info(
                f"模型 {item['model_ref']} 删除对 Magpie 无意义的字段: "
                f"{', '.join(sorted(item['removed']))}",
                event="config.models.prune",
                version="0.11.6",
                model_ref=item["model_ref"],
                removed=sorted(item["removed"]),
                reason="magpie_managed",
                backup=str(snapshot) if snapshot else "",
            )
    except Exception:  # pragma: no cover - 日志失败不该让迁移失败
        pass
    return new


#: 管线寿命 / 历史总结改造后失效、本次一并从 [chat] 删除的配置键。
#:
#: - ``group_chat_reply_lifespan``：管线不再按回复次数销毁，只按挂起静默超时重建；
#: - ``cost_pipeline_enabled`` / ``cost_pipeline_threshold``：成本续用决策（缓存命中后
#:   续用管线）随「按次数销毁」一起废弃，两个键再无读者；
#: - ``cache_retention_seconds`` / ``cache_hit_price_difference``：只喂给上面那套
#:   成本续用判定的 CacheCalculator，计算器本身已随判定一起删除；
#: - ``history_compaction_threshold_messages`` / ``history_compaction_ratio``：历史总结
#:   改成「管线静默超时销毁时压掉最近 N 条之外的全部」，由
#:   ``history_compaction_keep_messages``（默认 200）取代，阈值 + 比例这套切分法没有
#:   读者了。
_RETIRED_CHAT_KEYS_V117: tuple[str, ...] = (
    "group_chat_reply_lifespan",
    "cost_pipeline_enabled",
    "cost_pipeline_threshold",
    "cache_retention_seconds",
    "cache_hit_price_difference",
    "history_compaction_threshold_messages",
    "history_compaction_ratio",
    "private_chat_max_tokens",
)


def _record_retired_config_snapshot(
    version: str, removed: dict[str, Any], *, section: str = "chat"
) -> Any:
    """把被删键的原值写成 ``config_backup/retired_config_<version>.json``（回滚用）。

    写失败不影响迁移：快照只是可选的审计/回滚通道，真正的兜底是迁移前整份备份。
    """
    if not removed:
        return None
    try:
        import json
        import time

        from neobot_app.config.model_prune import prune_backup_dir

        target_dir = prune_backup_dir()
        path = target_dir / f"retired_config_{version}.json"
        payload = {
            "version": version,
            "section": section,
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "removed": removed,
        }
        target_dir.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
        return path
    except Exception:  # pragma: no cover - 环境异常时降级为「不留快照」
        return None


@Config.migration(from_version="0.11.6", to_version="0.11.7")
def migrate_v116_to_v117(old: dict) -> dict:
    """迁移 0.11.6 -> 0.11.7：删除管线寿命 / 历史总结改造后失效的 [chat] 配置键。

    上一轮把「按回复次数销毁管线」换成了「一直挂起到静默超时」，历史总结也改成
    「管线静默超时销毁时压掉最近 N 条之外的全部」，下面这些键因此再没有任何真实
    读者（``runtime/cache`` 的 CacheCalculator 与成本续用判定一并删除）——留在
    文件里就是「配了却不生效」，还会让面板整份保存被当作未知配置项拦下：

    - ``group_chat_reply_lifespan``（管线寿命）
    - ``cost_pipeline_enabled`` / ``cost_pipeline_threshold``（成本续用）
    - ``cache_retention_seconds`` / ``cache_hit_price_difference``（缓存计算器参数）
    - ``history_compaction_threshold_messages`` / ``history_compaction_ratio``
      （旧的「阈值 + 压缩比例」切分，由 ``history_compaction_keep_messages`` 取代）

    被删的非空值写进 ``<数据目录>/config_backup/retired_config_0.11.7.json``。
    迁移幂等：再跑一次没有可删内容就不写快照；``[chat]`` 缺失或形态不可识别时
    原样保留（只做能看懂的部分）。
    """
    new: dict[str, Any] = dict(old)
    new["version"] = "0.11.7"

    chat = old.get("chat")
    if not isinstance(chat, dict):
        # 形态不可识别（缺失 / 不是表）：原样保留，不做猜测
        if chat is not None:
            new["chat"] = chat
        return new

    removed = {name: chat[name] for name in _RETIRED_CHAT_KEYS_V117 if name in chat}
    if not removed:
        return new
    new["chat"] = {
        name: value for name, value in chat.items() if name not in removed
    }
    snapshot = _record_retired_config_snapshot("0.11.7", removed)
    try:
        from neobot_app.utils.logger import get_module_logger

        get_module_logger("config_migration").info(
            f"删除已失效的 chat 配置键: {', '.join(sorted(removed))}",
            event="config.chat.prune",
            version="0.11.7",
            removed=sorted(removed),
            backup=str(snapshot) if snapshot else "",
        )
    except Exception:  # pragma: no cover - 日志失败不该让迁移失败
        pass
    return new


_RETIRED_KEYS_V118: dict[tuple[str, ...], tuple[str, ...]] = {
    ("chat",): (
        "friend_description", "forward_message_display_threshold", "forward_message_max_nesting",
        "tool_result_full_keep", "tool_result_summary_chars", "silent_nudge_first_rounds",
        "silent_nudge_repeat_rounds", "silent_nudge_seconds", "silent_nudge_max",
        "message_timestamp_interval_seconds", "archive_fetch_window", "emoji_random_candidate_count",
        "emoji_favorite_limit", "emoji_page_size", "private_chat_warmup_history_count",
        "private_chat_reply_delay_seconds", "private_chat_new_message_collect_seconds",
        "post_reply_message_timeout_seconds", "wait_cooldown_seconds", "show_last_reply_markers",
    ),
    ("message",): ("max_length",),
    ("willing",): ("observe_window",),
    ("agent",): ("system", "file_operation"),
    ("agent", "problem_solver"): (
        "allow_sandbox_output", "reasoning_effort", "notification_retry_seconds", "max_retries",
        "startup_grace_seconds", "max_tasks_per_pipeline", "max_tokens",
    ),
    ("agent", "self_healing"): (
        "reasoning_effort", "traceback_threshold", "rate_threshold", "rate_window_seconds",
        "min_interval_seconds", "buffer_size", "max_tokens", "sandbox_debug_dir",
    ),
    ("agent", "browser"): ("data_dir", "hold_max_minutes", "auto_close_idle_seconds"),
    ("agent", "sandbox"): ("scan_interval_seconds", "temp_max_age_seconds", "temp_hold_max_minutes"),
    ("agent", "tools"): (
        "max_agent_iterations", "max_goal_rounds", "max_child_agents", "max_output_bytes",
        "review_tools_enabled", "review_max_tool_calls", "review_cache_ttl_seconds",
    ),
    ("agent", "creator", "drawing"): (
        "notification_retry_seconds", "max_retries", "startup_grace_seconds", "max_tasks_per_pipeline",
    ),
    ("agent", "creator", "emoji"): ("page_size",),
    ("agent", "creator", "gallery"): ("page_size",),
    ("agent", "vision_detect"): ("default_conf", "default_iou", "imgsz"),
    ("agent", "memory", "trigger"): ("max_summary_seconds",),
    ("agent", "memory", "archive"): ("auto_compact_chars",),
    ("agent", "memory", "favorability"): ("min_value", "max_value"),
    ("agent_model",): ("creator", "memory", "chat_interaction", "willingness", "scheduled_task"),
    ("asr",): ("provider",),
    ("avatars",): ("refresh_days", "fail_cooldown_seconds", "max_concurrent", "max_bytes", "keep_days"),
    ("web_search",): (
        "preview_pages_limit", "max_search_rounds", "variant_result_limit", "browser_timeout_seconds",
        "engine_timeout_seconds", "deepseek_timeout_seconds", "deepseek_quota_cooldown_seconds",
    ),
    ("bilibili",): (
        "live_interaction_at_only", "login_timeout_seconds", "max_replies_per_poll", "max_send_failures",
        "reply_cooldown_seconds", "live_interaction_cooldown_seconds", "live_interaction_max_reply_chars",
        "live_interaction_auto_look_interval_minutes", "live_interaction_summary_every",
        "live_interaction_screenshot_replies",
    ),
    ("tts",): ("response_format", "stream", "output_dir"),
    ("tts", "huoshan"): ("sample_rate", "uid"),
    ("tts", "reference_voice"): ("custom_name",),
    ("billing",): ("reload_on_change", "record_detail"),
    ("prompt_optimizations",): (
        "at_mention_reply", "gentle_language", "avoid_bot_chat", "complex_reply", "no_bluffing",
        "no_game_topics", "cross_chat", "no_echo_images", "valuable_reply",
    ),
}

_CHAT_ALIASES_V118 = {
    "native_vision_default_image_count": "native_vision_total_image_threshold",
    "group_Response_coefficient": "group_response_coefficient",
}


def clean_retired_config_v118(data: dict) -> bool:
    """原地清理退役项，供迁移及携带旧键的现版配置共用。"""
    removed: dict[str, Any] = {}
    for path, keys in _RETIRED_KEYS_V118.items():
        section = data
        for name in path:
            section = section.get(name)
            if not isinstance(section, dict):
                break
        if isinstance(section, dict):
            for key in keys:
                if key in section:
                    removed[".".join((*path, key))] = section.pop(key)

    chat = data.get("chat")
    if isinstance(chat, dict):
        for old_key, key in _CHAT_ALIASES_V118.items():
            if old_key in chat:
                value = chat.pop(old_key)
                removed[f"chat.{old_key}"] = value
                chat.setdefault(key, value)

    agent = data.get("agent")
    if isinstance(agent, dict) and "onebot" in agent:
        onebot = agent.pop("onebot")
        removed["agent.onebot"] = onebot
        if isinstance(onebot, dict):
            review = {key: onebot[key] for key in ("auto_review", "review_timeout_seconds") if key in onebot}
            if review:
                tools = agent.setdefault("tools", {})
                if isinstance(tools, dict):
                    tools.update(review)

    _record_retired_config_snapshot("0.11.8", removed, section="config")
    return bool(removed)


@Config.migration(from_version="0.11.7", to_version="0.11.8")
def migrate_v117_to_v118(old: dict) -> dict:
    """精简内部调参和死配置，合并 OneBot 审查设置并保存退役值快照。"""
    from copy import deepcopy

    new = deepcopy(old)
    clean_retired_config_v118(new)
    new["version"] = "0.11.8"
    return new


def ensure_legacy_adapter_mode(data: dict) -> None:
    """没有 version 字段的更老配置：按「老配置升级」语义补 onebot mode（就地修改）。"""
    adapter = data.get("adapter")
    migrated = dict(adapter) if isinstance(adapter, dict) else {}
    if not migrated.get("mode"):
        migrated["mode"] = "onebot"
    data["adapter"] = migrated
