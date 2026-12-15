from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from neobot_chat.providers import (
    AnthropicProvider,
    DeepSeekOfficialProvider,
    OpenAIProvider,
    Provider,
)
from neobot_chat.schema.exceptions import ValidationError


@dataclass(frozen=True)
class ModelPricing:
    """模型价格信息（本地成本估算；``billing_metric`` 无读者，已随 Magpie 托管删除）。"""

    input_price_per_mtokens: float = 0.0
    output_price_per_mtokens: float = 0.0
    cache_hit_price_per_mtokens: float = 0.0


@dataclass(frozen=True)
class ModelSettings:
    """模型运行设置。"""

    temperature: float | None = None
    max_output_tokens: int | None = None
    timeout_seconds: float = 120.0
    top_p: float | None = None
    frequency_penalty: float | None = None
    presence_penalty: float | None = None
    extra_body: dict[str, Any] = field(default_factory=dict)
    #: 生图接口形态：auto / edits / generations（仅生图模型使用）
    image_api: str = "auto"
    #: generations 模式下参考图的 JSON 字段名
    image_reference_param: str = "image"
    #: 顶层推理强度：配置层已解析好的最终值（None = 不单独下发）
    reasoning_effort: str | None = None
    #: 推理强度的下发格式：openai（reasoning_effort）或 claude（output_config.effort）。
    #: 由配置层解析好，provider 不再根据供应商名猜。
    reasoning_effort_format: str = "openai"


def _normalize_provider_kind(provider_name: str) -> str:
    normalized = provider_name.strip().casefold().replace("-", "_")
    if normalized in {"anthropic"}:
        return "anthropic"
    if normalized in {"deepseek", "deepseek_offical", "deepseek_official"}:
        return "deepseek"
    if normalized in {"openai"}:
        return "openai"
    # 默认按 OpenAI 兼容接口处理，便于接入自定义平台代理。
    return "openai"


@dataclass(frozen=True)
class RegisteredModel:
    """已注册模型。

    字段语义（与配置里的 ``ModelDefinition`` 一一对应）：

    - ``model_ref``：本机引用名，注册表的键，**不会发给供应商**；
    - ``display_name``：面板/日志里给人看的名字；
    - ``model_name``：**真正发给供应商的模型标识**，写进请求体 ``{"model": ...}``。
    """

    model_ref: str
    display_name: str
    provider_name: str
    model_name: str
    base_url: str
    api_key: str
    pricing: ModelPricing = field(default_factory=ModelPricing)
    settings: ModelSettings = field(default_factory=ModelSettings)
    native_vision: bool = False
    #: 模型类型（chat / image / vision / tts / other），仅用于展示与分组
    model_type: str = "chat"
    #: 是否跟随系统/环境变量代理；默认 False = 直连
    use_system_proxy: bool = False
    #: 计价脚本名（<数据目录>/Billing/<name>.py）；留空 = 走固定计费（spec(4) Part A）
    billing_script: str = ""
    #: 传给计价脚本的参数表（脚本内 ctx[\"billing_config\"]）
    billing_config: dict[str, Any] = field(default_factory=dict)
    #: 模型上下文窗口（tokens，来自模型目录/供应商元数据；0 = 未知）
    context_window: int = 0

    @property
    def provider_kind(self) -> str:
        return _normalize_provider_kind(self.provider_name)

    def create_provider(self) -> Provider:
        """根据注册信息创建 Provider 实例。

        返回前注入 ``registered_key``：用量记账必须能区分同一 ``model_name`` 的不同
        注册条目（spec(4) §4.1.1 / D19）；provider 是普通类，可直接挂属性。
        注意 ``registered_key`` 是**本机引用名**（``model_ref``），供应商侧永远看不到它。
        """
        provider = self._build_provider()
        # provider 是普通类（无 __slots__），可直接挂属性
        setattr(provider, "registered_key", self.model_ref)
        setattr(provider, "context_window", int(self.context_window or 0))
        return provider

    def _build_provider(self) -> Provider:
        """按供应商类型构造 Provider（不含 registered_key 注入）。"""
        if not self.base_url:
            raise ValidationError(f"Model '{self.model_ref}' is missing base_url")
        if not self.api_key:
            raise ValidationError(f"Model '{self.model_ref}' is missing api_key")

        if self.provider_kind == "anthropic":
            # AnthropicProvider 把 max_tokens 收窄成 int，与 Provider 基类的 int|None 不兼容
            return AnthropicProvider(  # type: ignore[return-value]
                api_key=self.api_key,
                model=self.model_name,
                native_vision=self.native_vision,
                base_url=self.base_url,
                max_tokens=self.settings.max_output_tokens or 4096,
                timeout=self.settings.timeout_seconds,
                temperature=self.settings.temperature,
                top_p=self.settings.top_p,
                extra_body=self.settings.extra_body,
                use_system_proxy=self.use_system_proxy,
                reasoning_effort=self.settings.reasoning_effort,
                reasoning_effort_format=self.settings.reasoning_effort_format,
            )

        if self.provider_kind == "deepseek":
            return DeepSeekOfficialProvider(
                api_key=self.api_key,
                model=self.model_name,
                native_vision=self.native_vision,
                base_url=self.base_url,
                timeout=self.settings.timeout_seconds,
                temperature=self.settings.temperature,
                max_tokens=self.settings.max_output_tokens,
                top_p=self.settings.top_p,
                frequency_penalty=self.settings.frequency_penalty,
                presence_penalty=self.settings.presence_penalty,
                extra_body=self.settings.extra_body,
                use_system_proxy=self.use_system_proxy,
                reasoning_effort=self.settings.reasoning_effort,
                reasoning_effort_format=self.settings.reasoning_effort_format,
            )

        return OpenAIProvider(
            api_key=self.api_key,
            model=self.model_name,
            native_vision=self.native_vision,
            base_url=self.base_url,
            timeout=self.settings.timeout_seconds,
            temperature=self.settings.temperature,
            max_tokens=self.settings.max_output_tokens,
            top_p=self.settings.top_p,
            frequency_penalty=self.settings.frequency_penalty,
            presence_penalty=self.settings.presence_penalty,
            extra_body=self.settings.extra_body,
            use_system_proxy=self.use_system_proxy,
            reasoning_effort=self.settings.reasoning_effort,
            reasoning_effort_format=self.settings.reasoning_effort_format,
        )


class ModelRegistry:
    """模型注册中心。"""

    def __init__(self) -> None:
        self._models: dict[str, RegisteredModel] = {}

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(self._models.keys())

    def clear(self) -> None:
        self._models.clear()

    def register(self, model: RegisteredModel, *, replace: bool = True) -> None:
        if not replace and model.model_ref in self._models:
            raise ValidationError(
                f"Model '{model.model_ref}' is already registered"
            )
        self._models[model.model_ref] = model

    def get(self, model_ref: str) -> RegisteredModel:
        """按**引用名**取已注册模型（不是发给供应商的模型名）。"""
        try:
            return self._models[model_ref]
        except KeyError as exc:
            raise ValidationError(f"Model '{model_ref}' is not registered") from exc

    def create_provider(self, model_ref: str) -> Provider:
        return self.get(model_ref).create_provider()

    def items(self) -> tuple[tuple[str, RegisteredModel], ...]:
        return tuple(self._models.items())


model_registry = ModelRegistry()


def get_model_registry() -> ModelRegistry:
    return model_registry


def register_model(model: RegisteredModel, *, replace: bool = True) -> None:
    model_registry.register(model, replace=replace)


def get_registered_model(model_ref: str) -> RegisteredModel:
    return model_registry.get(model_ref)


def create_provider(model_ref: str) -> Provider:
    return model_registry.create_provider(model_ref)
