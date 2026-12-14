"""配置加载器"""

from dataclasses import fields, is_dataclass
from pathlib import Path
import time
from typing import Any, Dict, Tuple, Type, TypeVar

import tomlkit

from neobot_app.config.availability import (
    DegradeEverythingPolicy,
    ModelAvailabilityPolicy,
    ModelFinding,
)
from neobot_app.config.loader.backup import backup_config
from neobot_app.config.loader.converter import dataclass_to_toml, dict_to_dataclass
from neobot_app.utils.atomic import atomic_write_text
from neobot_app.utils.logger import get_module_logger

T = TypeVar("T")
logger = get_module_logger("config_loader")


class ConfigLoadError(RuntimeError):
    """配置加载失败（缺失必需配置项、无法生成配置文件等）。

    由调用方决定处理方式：启动路径可以打印清单后退出，
    reload 路径应记录错误并保持旧配置生效。
    """


def _atomic_write_text(path: Path, text: str) -> None:
    """原子写入文本文件（同目录临时文件 + fsync + os.replace + 占用重试）。

    config.toml 有三个写入者（本模块、面板、命令系统），直接 `open(w)`
    截断写在崩溃/并发下可能留下半截文件，下次启动即解析失败。
    统一走 neobot_app.utils.atomic：Windows 上目标被编辑器/杀软短暂占用时
    会重试，否则「补全缺失项」的写回会静默失败（只记 error 日志）。
    """
    atomic_write_text(path, text)


def _build_provider_extra_body(
    provider_name: str,
    settings_config: Any,
    *,
    model_type: str = "",
) -> dict[str, Any]:
    """合成 provider 私有键（DeepSeek 思考参数）。

    生图模型一律不注入：这些私有键会在 drawing/service.py 的
    payload.update(extra_body) 里被无过滤地塞进生图请求体（spec(4) 2.5 的既有缺陷）。
    """
    if settings_config is None:
        return {}

    from neobot_app.config.schemas.bot import normalize_model_type

    if normalize_model_type(model_type) == "image":
        return {}

    provider_kind = provider_name.strip().casefold().replace("-", "_")
    if provider_kind not in {"deepseek", "deepseek_offical", "deepseek_official"}:
        return {}

    thinking_mode = _normalize_deepseek_thinking_mode(getattr(settings_config, "deepseek_thinking_mode", True))

    reasoning_effort = str(getattr(settings_config, "deepseek_reasoning_effort", "high")).strip().casefold()

    probability = getattr(settings_config, "deepseek_random_thinking_probability", 0.6)
    try:
        random_probability = float(probability)
    except (TypeError, ValueError):
        random_probability = 0.6
    random_probability = max(0.0, min(1.0, random_probability))

    return {
        "__deepseek_thinking_mode__": thinking_mode,
        "__deepseek_reasoning_effort__": reasoning_effort,
        "__deepseek_random_thinking_probability__": random_probability,
    }


def _normalize_deepseek_thinking_mode(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    normalized = str(value).strip().casefold()
    if normalized in {"true", "1", "yes", "on", "enabled", "enable"}:
        return "true"
    if normalized in {"random"}:
        return "random"
    return "false"


def _resolve_enabled_params(
    settings_config: Any,
    *,
    key: str,
    provider_name: str,
    model_type: str,
) -> set[str]:
    """按 enabled_params + scope 求出真正生效的可选参数名（其余记 warning 后忽略）。

    未知名（不在目录里）与不适用名（scope 不匹配）都必须显式告警：
    “配了却不生效”是最难排查的黑洞（spec(4) 4.7）。
    """
    from neobot_app.config.model_params import resolve_enabled_params

    enabled = list(getattr(settings_config, "enabled_params", None) or [])
    applied, unknown, inapplicable = resolve_enabled_params(enabled, provider=provider_name, model_type=model_type)
    for name in unknown:
        logger.warning(f"模型 {key} 的可选参数 {name} 不在参数目录中，已忽略（未知参数请改用 extra_body 自定义参数）")
    for name in inapplicable:
        logger.warning(
            f"模型 {key} 的可选参数 {name} 不适用于 "
            f"provider={provider_name or '?'} / model_type={model_type or '?'}，已忽略"
        )
    return set(applied)


def _build_runtime_extra_body(
    settings_config: Any,
    *,
    key: str,
    provider_name: str,
    model_type: str,
) -> dict[str, Any]:
    """运行时 extra_body = 用户自定义参数 ∪ provider 内部键（内部键在后，不可覆盖）。"""
    from neobot_app.config.model_params import extra_body_reserved_keys

    user_extra_body = dict(getattr(settings_config, "extra_body", None) or {})
    reserved = extra_body_reserved_keys(user_extra_body)
    if reserved:
        logger.warning(
            f"模型 {key} 的自定义参数使用了保留键（__ 前缀，属内部命名空间），已忽略: " + "、".join(reserved)
        )
        user_extra_body = {name: value for name, value in user_extra_body.items() if name not in set(reserved)}
    internal = _build_provider_extra_body(provider_name, settings_config, model_type=model_type)
    return {**user_extra_body, **internal}


def _resolve_model_reasoning_effort(
    model_config: Any,
    *,
    key: str,
    provider_name: str,
    model_type: str,
) -> tuple[str | None, str]:
    """解析模型库顶层的推理强度，返回（最终下发值, 下发格式）。

    生图 / TTS 模型没有推理强度概念；非法值或 Claude 系不支持的档位一律记 warning
    后忽略——「配了却不生效」必须能一眼看到，不能静默丢弃。
    """
    from neobot_app.config.reasoning_effort import resolve_reasoning_effort
    from neobot_chat.reasoning import DEEPSEEK_EFFORT_MAP
    from neobot_app.config.schemas.bot import normalize_model_type
    from neobot_chat.models import _normalize_provider_kind

    raw = str(getattr(model_config, "reasoning_effort", "") or "").strip()
    provider_kind = _normalize_provider_kind(provider_name or "")
    effort, output_format = resolve_reasoning_effort(raw, provider_kind=provider_kind)

    if normalize_model_type(model_type) in {"image", "tts"}:
        if raw:
            logger.warning(f"模型 {key} 的推理强度（{raw}）对 {model_type} 模型无意义，已忽略")
        return None, "openai"

    if raw and effort is None:
        wanted = "Claude 系（output_config.effort）" if output_format == "claude" else "OpenAI 系（reasoning_effort）"
        logger.warning(
            f"模型 {key} 的推理强度取值 {raw} 无效"
            f"（provider={provider_name or '?'} 走 {wanted}），已忽略；"
            "可用值见模型库条目的 reasoning_effort 下拉"
        )
        return None, output_format

    if provider_kind == "deepseek" and effort:
        # DeepSeek 只接受 low / high / max：归并过的档位、以及 thinking 关闭时的丢弃，都必须说出来，
        # 否则「面板显示 low / max，实际下发 high / 根本不发」无从排查。
        configured = str(raw).strip().casefold()
        effective = DEEPSEEK_EFFORT_MAP.get(configured)
        if effective is not None and effective != configured:
            logger.warning(
                f"模型 {key} 的推理强度 {configured} 在 DeepSeek 官方只支持 low / high / max，已按 {effective} 处理"
            )
        thinking_mode = _normalize_deepseek_thinking_mode(
            getattr(getattr(model_config, "settings", None), "deepseek_thinking_mode", "enabled")
        )
        if thinking_mode == "false":
            logger.warning(
                f"模型 {key} 的思考模式已关闭（settings.deepseek_thinking_mode），推理强度 {effort} 不会下发"
            )
    return effort, output_format


def _infer_missing_model_params(existing_data: dict[Any, Any]) -> list[str]:
    """R12：旧配置缺 enabled_params 时按“值 ≠ schema 默认值”推断一次并写回。

    只在配置文件里**没有** enabled_params 的模型条目上执行；推断结果直接写进待落盘的
    原始数据（随后由 dataclass_to_toml 补全并原子写回），并登记模型引用名供面板提示
    「已按旧配置推断，请复核」。
    """
    from neobot_app.config.model_params import infer_enabled_params, mark_inferred

    models_raw = existing_data.get("models")
    if not isinstance(models_raw, dict):
        return []
    registry = models_raw.get("registry")
    if not isinstance(registry, list):
        return []
    inferred_keys: list[str] = []
    for entry in registry:
        if not isinstance(entry, dict):
            continue
        settings_raw = entry.get("settings")
        if not isinstance(settings_raw, dict) or "enabled_params" in settings_raw:
            continue
        inferred = infer_enabled_params(settings_raw)
        settings_raw["enabled_params"] = inferred
        # 兼容两种写法：迁移前叫 key，迁移后叫 model_ref（都是「本机引用名」）。
        model_ref = str(entry.get("model_ref") or entry.get("key") or "").strip()
        if model_ref:
            inferred_keys.append(model_ref)
        logger.info(
            f"模型 {model_ref or '?'} 的配置缺少 enabled_params，已按旧配置推断: "
            + (", ".join(inferred) if inferred else "（无可选参数需要启用）")
        )
    if inferred_keys:
        mark_inferred(inferred_keys)
    return inferred_keys


def _check_placeholders(obj: Any, path: str = "") -> list[str]:
    """递归检查配置对象中的占位符值"""
    from dataclasses import is_dataclass

    placeholders = []
    if not is_dataclass(obj):
        return placeholders

    for field in fields(obj):
        field_path = f"{path}.{field.name}" if path else field.name
        value = getattr(obj, field.name)

        # 检查是否标记为占位符
        if field.metadata.get("placeholder") and value == field.default:
            placeholders.append(field_path)

        # 递归检查嵌套对象
        if is_dataclass(value):
            placeholders.extend(_check_placeholders(value, field_path))

    return placeholders


class Config:
    """配置管理类"""

    _migrations: Dict[Tuple[str, str], Any] = {}

    @classmethod
    def migration(cls, from_version: str, to_version: str):
        """配置迁移装饰器"""

        def decorator(func):
            cls._migrations[(from_version, to_version)] = func
            return func

        return decorator

    @classmethod
    def _resolve_migration_chain(cls, current_version: str, target_version: str) -> list[tuple[str, str]]:
        """解析 current -> target 的迁移链（支持多步迁移，如 0.3.0->0.4.0->0.5.0）。"""
        chain: list[tuple[str, str]] = []
        version = current_version
        seen: set[str] = set()
        while version != target_version:
            if version in seen:
                return []
            seen.add(version)
            candidates = [pair for pair in cls._migrations if pair[0] == version]
            if not candidates:
                return []
            # 优先直达目标版本，否则按版本号排序取下一步
            candidates.sort(key=lambda pair: (pair[1] != target_version, pair[1]))
            step = candidates[0]
            chain.append(step)
            version = step[1]
        return chain

    @classmethod
    def _apply_migrations(cls, data: dict, current_version: str, target_version: str) -> dict:
        """应用配置迁移（逐级链式执行，保证跨多个版本升级也能正确迁移）。"""
        if current_version == target_version:
            return data

        chain = cls._resolve_migration_chain(current_version, target_version)
        if not chain:
            logger.warning(f"未找到迁移路径: {current_version} -> {target_version}")
            return data

        migrated = data
        for from_version, to_version in chain:
            logger.info(f"应用配置迁移: {from_version} -> {to_version}")
            migrated = cls._migrations[(from_version, to_version)](migrated)
            if not isinstance(migrated, dict):
                raise TypeError(f"配置迁移 {from_version} -> {to_version} 必须返回 dict")
            # 迁移函数可能忘记写版本号，这里强制推进，避免链式迁移卡住
            migrated["version"] = to_version
        return migrated

    @classmethod
    def register_models(
        cls,
        config_obj: Any,
        *,
        availability_policy: ModelAvailabilityPolicy | None = None,
    ):
        """根据「模型库 + 调用方引用」注册模型。

        每个模型库条目按 key 注册一次；调用方（主对话/Agent/视觉/TTS/生图）
        只引用 key。未启用功能的模型（creator_image_models、tts_model）跳过注册与
        Key 校验。

        缺配置的模型如何处置**由策略决定**（``availability_policy``），本方法只负责
        收集事实、按结论记录日志并注册可用模型：

        - 默认 ``DegradeEverythingPolicy``：缺 Key 一律降级 —— 对应功能不可用，
          但进程照常启动，用户可以进面板补齐配置。这是「先有界面再修配置」的
          运行模式所需要的；缺 Key 把进程带走，等于把用来修配置的界面也带走。
        - 传入 ``ModelAvailabilityPolicy()`` 可恢复「必需角色缺配置即致命」的
          严格语义（缺 Key 抛 ``ConfigLoadError``）。
        """
        models_config = getattr(config_obj, "models", None)
        if models_config is None:
            return None

        if not is_dataclass(models_config):
            raise TypeError("config.models 必须是 dataclass")

        from neobot_app.config.schemas.env import EnvConfig
        from neobot_chat import (
            ModelPricing,
            ModelSettings,
            RegisteredModel,
            get_model_registry,
        )

        policy = availability_policy or DegradeEverythingPolicy()

        def _feature_enabled(role: str) -> bool:
            if role == "tts_model":
                return bool(getattr(getattr(config_obj, "tts", None), "enabled", False))
            if role == "creator_image_models":
                return bool(
                    getattr(getattr(config_obj, "agent", None), "creator", None)
                    and getattr(getattr(config_obj, "agent", None).creator, "enabled", False)
                )
            return True

        registry = get_model_registry()

        pending: list[tuple] = []
        findings: list[ModelFinding] = []

        # 模型库自检：引用名是调用方唯一的定位手段。
        # by_ref() 会跳过空引用名的条目，字典推导又会用后写覆盖同名条目 ——
        # 两者都不报错，于是「配置写了却没生效」变成没有任何线索的静默故障。
        # 这里在注册前把两类问题都明确说出来。
        registry_items = list(getattr(models_config, "registry", None) or [])
        ref_positions: dict[str, list[int]] = {}
        for position, item in enumerate(registry_items, start=1):
            item_ref = str(getattr(item, "model_ref", "") or "").strip()
            if not item_ref:
                logger.warning(
                    f"模型库第 {position} 个条目缺少引用名（model_ref），该条目将被忽略："
                    f"provider={getattr(item, 'provider', '') or '-'} "
                    f"model_name={getattr(item, 'model_name', '') or '-'}。"
                    "请为它补一个唯一引用名，否则调用方无法引用到它"
                )
                continue
            ref_positions.setdefault(item_ref, []).append(position)
        for dup_ref, positions in ref_positions.items():
            if len(positions) > 1:
                joined = "、".join(f"第 {position} 个" for position in positions)
                logger.warning(
                    f"模型库存在重复引用名 {dup_ref}（{joined}条目）："
                    "只有最后一个会生效，其余条目无法被调用方引用；请改成互不相同的名字"
                )

        # 调用方引用了模型库里不存在的引用名：致命或降级由策略判定
        by_ref = getattr(models_config, "by_ref", None)
        if callable(by_ref):
            library_keys = set(by_ref())
        else:
            # 不静默兜底：探测不到就明确说出来。上一版这里用 hasattr 探测旧方法名，
            # 改名后恒为 False，导致所有合法引用被误报为「不存在」（issue #68）。
            library_keys = set()
            logger.warning("配置对象的 models 段没有 by_ref()，「引用名是否存在」这项校验已跳过")
        assignments = getattr(models_config, "assignments", None)
        if assignments is not None and hasattr(assignments, "items"):
            for ref_role, ref_value in assignments.items():
                if ref_value in library_keys:
                    continue
                if not _feature_enabled(ref_role):
                    logger.debug(f"{ref_role} 对应功能未启用，跳过缺失模型检查: {ref_value}")
                    continue
                findings.append(
                    ModelFinding(
                        role=ref_role,
                        model_ref=str(ref_value),
                        missing=(f"调用方 {ref_role} 引用了模型库中不存在的引用名: {ref_value}",),
                    )
                )

        iter_role_models = getattr(models_config, "iter_role_models", None)
        if callable(iter_role_models):
            registrations = list(iter_role_models())
        else:
            registrations = [
                (item.name, getattr(models_config, item.name))
                for item in fields(models_config)
                if is_dataclass(getattr(models_config, item.name))
            ]  # 兼容「按角色字段直接持有模型」的旧结构，与模型库无关

        registered_refs: set[str] = set()
        for role, model_config in registrations:
            if not is_dataclass(model_config):
                continue
            if not _feature_enabled(role):
                logger.debug(f"{role} 对应功能未启用，跳过注册与校验")
                continue

            # model_ref 是本机引用名（注册表键），model_name 才是发给供应商的模型标识。
            model_ref = str(getattr(model_config, "model_ref", "") or "").strip()
            if not model_ref:
                findings.append(
                    ModelFinding(
                        role=role,
                        model_ref="",
                        missing=("引用的模型缺少 model_ref（模型库条目的引用名不能为空）",),
                    )
                )
                continue
            if model_ref in registered_refs:
                continue

            provider_name = getattr(model_config, "provider", "").strip()
            model_name = getattr(model_config, "model_name", "").strip()
            display_name = getattr(model_config, "display_name", model_ref).strip()
            if role == "primary_chat_model" and "模型编号0" not in display_name:
                display_name = f"{display_name}（Agent模型编号0）"

            missing: list[str] = []
            if not provider_name:
                missing.append("provider 配置")
            if not model_name:
                missing.append("model_name 配置")

            platform_config = None
            if provider_name:
                platform_config = EnvConfig.get_api_platform_config(provider_name)
                if not platform_config.url:
                    missing.append(f"平台 {provider_name}_URL 配置")
                if not platform_config.api_key:
                    missing.append(f"平台 {provider_name}_APIKey 配置")

            if missing:
                findings.append(ModelFinding(role=role, model_ref=model_ref, missing=tuple(missing)))
                continue
            registered_refs.add(model_ref)

            pricing_config = getattr(model_config, "pricing", None)
            settings_config = getattr(model_config, "settings", None)
            pricing = ModelPricing(
                input_price_per_mtokens=getattr(pricing_config, "input_price_per_mtokens", 0.0),
                output_price_per_mtokens=getattr(pricing_config, "output_price_per_mtokens", 0.0),
                cache_hit_price_per_mtokens=getattr(pricing_config, "cache_hit_price_per_mtokens", 0.0),
                billing_metric=getattr(pricing_config, "billing_metric", ""),
            )
            from neobot_app.config.schemas.bot import normalize_model_type

            model_type_value = normalize_model_type(getattr(model_config, "model_type", "chat"))
            reasoning_effort, reasoning_effort_format = _resolve_model_reasoning_effort(
                model_config,
                key=model_ref,
                provider_name=provider_name,
                model_type=model_type_value,
            )
            if reasoning_effort:
                # 「配了却没生效」最难排查：生效值必须在启动日志里能直接看到
                logger.debug(f"模型 {model_ref} 的推理强度: {reasoning_effort}（{reasoning_effort_format} 系）")
            # 只下发 enabled_params 里、且 scope 匹配的可选参数；其余值原地保留在配置里
            enabled_params = _resolve_enabled_params(
                settings_config,
                key=model_ref,
                provider_name=provider_name,
                model_type=model_type_value,
            )

            def _optional(name: str, default: Any) -> Any:
                if name not in enabled_params:
                    return default
                return getattr(settings_config, name, default)

            settings = ModelSettings(
                temperature=getattr(settings_config, "temperature", None),
                max_output_tokens=getattr(settings_config, "max_output_tokens", None),
                timeout_seconds=getattr(settings_config, "timeout_seconds", 120.0),
                top_p=getattr(settings_config, "top_p", None),
                frequency_penalty=_optional("frequency_penalty", None),
                presence_penalty=_optional("presence_penalty", None),
                extra_body=_build_runtime_extra_body(
                    settings_config,
                    key=model_ref,
                    provider_name=provider_name,
                    model_type=model_type_value,
                ),
                image_api=str(_optional("image_api", "auto") or "auto"),
                image_reference_param=str(_optional("image_reference_param", "image") or "image"),
                reasoning_effort=reasoning_effort,
                reasoning_effort_format=reasoning_effort_format,
            )
            pending.append(
                (
                    model_ref,
                    display_name,
                    provider_name,
                    model_name,
                    platform_config,
                    pricing,
                    settings,
                    bool(getattr(model_config, "native_vision", False)),
                    provider_name.casefold() != "magpie"
                    and bool(getattr(model_config, "use_system_proxy", False)),
                    model_type_value,
                    str(getattr(model_config, "billing_script", "") or "").strip(),
                    dict(getattr(model_config, "billing_config", None) or {}),
                )
            )

        report = policy.classify(findings)
        # 控制台保留一条行动明确的摘要，同平台缺 Key 的逐模型清单留给 DEBUG 文件。
        # 完整事实仍在 report / ConfigLoadError 中，不能因降噪丢掉具体角色和缺失项。
        for message in report.degraded_messages():
            logger.debug(f"{message}，该功能将被降级禁用", event="config.model_unavailable")
        if report.has_fatal:
            message = report.fatal_message()
            logger.debug(message, event="config.model_validation_detail")
            logger.warning(
                "模型配置校验未通过，请补齐必需配置",
                event="config.model_validation_failed",
                missing_settings=sorted({reason for item in report.fatal for reason in item.missing}),
            )
            raise ConfigLoadError(message)
        if report.has_degraded:
            unavailable_count = len({item.model_ref or item.role for item in report.degraded})
            missing_settings = sorted({reason for item in report.degraded for reason in item.missing})
            missing_summary = (
                missing_settings[0].removeprefix("平台 ").removesuffix(" 配置")
                if len(missing_settings) == 1
                else f"{len(missing_settings)} 项模型配置"
            )
            logger.warning(
                f"{unavailable_count} 个模型缺少 {missing_summary}，请在网页面板补齐配置",
                event="config.models_degraded",
                available_count=len(pending),
                unavailable_count=unavailable_count,
                missing_settings=missing_settings,
            )

        registry.clear()

        registered_count = 0
        for (
            model_ref,
            display_name,
            provider_name,
            model_name,
            platform_config,
            pricing,
            settings,
            native_vision,
            use_system_proxy,
            model_type,
            billing_script,
            billing_config,
        ) in pending:
            registry.register(
                RegisteredModel(
                    model_ref=model_ref,
                    display_name=display_name,
                    provider_name=provider_name,
                    model_name=model_name,
                    base_url=platform_config.url,
                    api_key=platform_config.api_key,
                    pricing=pricing,
                    settings=settings,
                    native_vision=native_vision,
                    use_system_proxy=use_system_proxy,
                    model_type=model_type,
                    billing_script=billing_script,
                    billing_config=billing_config,
                )
            )
            registered_count += 1
            # 左边是引用名（本机用），右边才是发出去的模型名 —— 排查时别把两者看混。
            logger.debug(f"已注册模型: {model_ref} -> {provider_name}/{model_name}")

        log = logger.debug if report.has_degraded else logger.info
        log(f"模型注册完成，共注册 {registered_count} 个模型")
        return registry

    @classmethod
    def load(
        cls,
        file_path: Path,
        schema: Type[T],
        *,
        availability_policy: ModelAvailabilityPolicy | None = None,
    ) -> T:
        """加载配置文件，如果不存在则生成，如果存在则检查并补全缺失项。

        ``availability_policy`` 透传给 ``register_models``：缺配置的模型是致命还是
        降级，由调用方按运行模式选择（默认全部降级，见 ``register_models``）。
        """
        # 注册配置迁移(migrate_* 装饰器在 import 时注册)。
        # 必须在首次 load 前完成;懒加载避免模块初始化阶段的循环依赖。
        from neobot_app.config import migrations as _migrations  # noqa: F401

        started_at = time.monotonic()
        logger.debug("开始加载配置文件", event="config.loading", path=str(file_path))

        existing_data: dict[Any, Any] = {}
        file_exists = file_path.exists()
        load_error: Exception | None = None

        if file_exists:
            try:
                # utf-8-sig 兼容 Windows 记事本保存的 UTF-8 BOM(否则 tomlkit 抛
                # EmptyKeyError,整份配置会被当作损坏重置为默认值,造成数据丢失)
                with open(file_path, "r", encoding="utf-8-sig") as f:
                    existing_data = tomlkit.parse(f.read()).unwrap()

                current_version = existing_data.get("version")
                target_version = getattr(schema(), "version", None)
                if current_version and target_version and current_version != target_version:
                    logger.info(f"检测到配置版本变化: {current_version} -> {target_version}")
                    existing_data = cls._apply_migrations(existing_data, current_version, target_version)
                elif not current_version:
                    # 没有版本号的更老配置：按升级语义补 onebot（新部署走 schema 默认 official）
                    from neobot_app.config.migrations import ensure_legacy_adapter_mode

                    ensure_legacy_adapter_mode(existing_data)
            except Exception as e:
                logger.error(f"读取配置文件失败: {e}")
                load_error = e
                existing_data = {}

        if load_error is not None:
            # 解析失败时绝不能继续走「补全缺失项 → 写回」：dataclass_to_toml 会把
            # schema 的所有字段都当成缺失项，等于用默认值整份覆盖用户配置
            # （只有 config_backup/ 能人工救回）。宁可启动失败并报出原因。
            raise ConfigLoadError(
                f"配置文件解析失败，已保持原文件不变：{file_path}\n"
                f"原因: {load_error}\n"
                "请修复该文件（或先移走它重新生成）后重试。"
            )

        if file_exists and existing_data:
            # R12：旧 config.toml 缺 enabled_params 时推断一次并写回（不丢值、不改行为）
            _infer_missing_model_params(existing_data)

        toml_doc, missing_required, missing_optional = dataclass_to_toml(
            schema, existing_data if file_exists else None, is_root=True
        )

        # 只在首次生成或有缺失项时写入文件
        should_write = not file_exists or missing_required or missing_optional

        if should_write:
            if missing_required:
                logger.warning(
                    "配置缺少必填项，请填写后重新加载",
                    event="config.required_missing",
                    path=str(file_path),
                    missing_keys=missing_required,
                )
            if missing_optional:
                logger.debug(
                    "配置将补全可选项默认值",
                    path=str(file_path),
                    missing_keys=missing_optional,
                )

            if file_exists:
                # 备份目录按配置文件位置派生:生产环境等价于全局
                # CONFIG_BACKUP_DIR(DATA_DIR/config_backup),同时隔离测试/
                # 外部工具对真实备份目录的污染与误删
                backup_config(file_path, file_path.parent / "config_backup")

            assert toml_doc is not None, "toml_doc should not be None for valid dataclass"
            try:
                _atomic_write_text(file_path, tomlkit.dumps(toml_doc))
                logger.info(f"配置文件已{'更新并补全缺失项' if file_exists else '生成'}", path=str(file_path))
            except Exception as e:
                logger.error(f"写入配置文件失败: {e}")
                if not file_exists:
                    raise ConfigLoadError(f"无法生成配置文件 {file_path}，请检查目录写入权限") from e

        try:
            with open(file_path, "r", encoding="utf-8-sig") as f:
                config_dict = tomlkit.parse(f.read()).unwrap()
            config_obj = dict_to_dataclass(config_dict, schema)

            # 检查占位符值
            placeholders = _check_placeholders(config_obj)
            if placeholders:
                logger.warning(
                    "配置项仍为占位符，请填写实际值",
                    event="config.placeholders_found",
                    path=str(file_path),
                    keys=placeholders,
                )

            cls.register_models(config_obj, availability_policy=availability_policy)
            logger.info(
                "配置文件加载完成",
                event="config.loaded",
                path=str(file_path),
                duration_seconds=round(time.monotonic() - started_at, 3),
            )
            return config_obj
        except ConfigLoadError:
            raise
        except Exception as e:
            logger.error(f"解析配置文件失败: {e}")
            raise
