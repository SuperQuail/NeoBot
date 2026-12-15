"""思考（reasoning / thinking）的存储与回放策略 —— 跨 provider 的唯一口径。

NeoBot 的方向是「**历史完整保留并回放**」：工具调用记录、工具返回内容、思考都要在下一轮
请求里回到模型面前（现代 harness 的做法）。但**回放落点必须跟着 provider 能力走**，
一刀切会打出 400，所以这里把「能力声明」和「回放开关」做成可断言的纯函数：

===========================  ==========================  ==================================================
provider                     能力声明（``reasoning_replay_policy``）     回放落点
===========================  ==========================  ==================================================
DeepSeek 官方               ``when_tools``               携带 ``tools`` 的请求把历史 ``reasoning_content``
                                                        原样回传（官方文档：无 tools 时会被忽略，不发更安全）
Anthropic                   ``always``                   带 ``tool_use`` 的多轮把 ``thinking`` /
                                                        ``redacted_thinking`` 块（含 ``signature``）
                                                        原样放在 assistant 消息最前
OpenAI 及其它 OpenAI 兼容   ``never``                    Chat Completions 没有 reasoning 输入字段，
                                                        硬塞会 400（也不该假定中转站会忽略）
===========================  ==========================  ==================================================

载体分两层（两层都由 :func:`extract_reasoning` 读出，避免再出现「生产方写 A、消费方读 B」）：

* **provider 命名空间** ``extensions["deepseek"]`` / ``extensions["anthropic"]``：
  只有该 provider 才读得懂的原始数据（Anthropic 的签名块只存在这里）；
* **中立载体** ``extensions["reasoning"] = {"provider", "text", "redacted"}``：
  面板、观测与跨 provider 的消息搬运用它。

排查开关：环境变量 ``NEOBOT_REASONING_REPLAY``（``off`` 全局关闭回放以便对照；
``on`` 让 ``when_tools`` 的 provider 在**没有** tools 时也回放；``auto``/未设置 = 按能力）。
开关**不会**让 ``never`` 的 provider 回放——那是必然 400 的写法，不是排查手段。
"""

from __future__ import annotations

from os import environ
from typing import Any

#: provider 不认 reasoning 输入字段：永不回放
REPLAY_NEVER = "never"
#: 只在本次请求携带 ``tools`` 时回放（DeepSeek 的官方要求）
REPLAY_WHEN_TOOLS = "when_tools"
#: 总是回放（Anthropic extended thinking）
REPLAY_ALWAYS = "always"

#: 合法能力声明
REPLAY_POLICIES = frozenset({REPLAY_NEVER, REPLAY_WHEN_TOOLS, REPLAY_ALWAYS})

#: 中立载体键：``extensions[REASONING_KEY] = {"provider", "text", "redacted"}``
REASONING_KEY = "reasoning"

#: 回放开关（排查用）：``off`` / ``on`` / ``auto``
ENV_REASONING_REPLAY = "NEOBOT_REASONING_REPLAY"

_FALSEY = frozenset({"0", "false", "off", "no", "none"})


def replay_policy_of(provider: Any) -> str:
    """provider 自己声明的回放能力；缺省 ``never``（拿不准就不回放）。"""
    declared = getattr(provider, "reasoning_replay_policy", None)
    if callable(declared):
        try:
            declared = declared()
        except Exception:  # pragma: no cover - 能力声明不该抛异常
            declared = None
    value = str(declared or "").strip().casefold()
    return value if value in REPLAY_POLICIES else REPLAY_NEVER


def replay_switch() -> bool | None:
    """排查开关：``None`` = 按 provider 能力；``True`` / ``False`` = 强制开 / 关。"""
    raw = environ.get(ENV_REASONING_REPLAY)
    if raw is None:
        return None
    value = raw.strip().casefold()
    if not value or value == "auto":
        return None
    return value not in _FALSEY


def provider_label(provider: Any) -> str:
    """provider 的思考口径标签（写进中立载体的 ``provider`` 字段，供排障/面板区分）。"""
    explicit = getattr(provider, "reasoning_provider_label", None)
    if isinstance(explicit, str) and explicit:
        return explicit
    name = type(provider).__name__.casefold()
    if "deepseek" in name:
        return "deepseek"
    if "anthropic" in name or "claude" in name:
        return "anthropic"
    if "openai" in name:
        return "openai"
    return name or "unknown"


def should_replay(provider: Any, *, has_tools: bool = False) -> bool:
    """本次请求是否要把历史思考回放给模型。

    ``never`` 的 provider 永远不回放（硬塞必 400）；``when_tools`` 看本次请求有没有
    tools；``always`` 一律回放。开关只会在这个结论上做「关掉」或「放宽 when_tools」
    两件事，不会凭空给不认这个字段的 provider 塞字段。
    """
    switch = replay_switch()
    if switch is False:
        return False
    policy = replay_policy_of(provider)
    if policy == REPLAY_NEVER:
        return False
    if policy == REPLAY_ALWAYS:
        return True
    return bool(has_tools) or switch is True


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


#: 不随历史消息回传的 extensions 键：
#: - ``usage`` / ``finish_reason`` / ``native_vision_fallback``：只服务观测；
#: - ``reasoning``：中立载体，下一轮的落点由能力声明重新决定；
#: - ``deepseek``：其中只有 ``reasoning_content``，与 ``reasoning`` 载体重复。
_NON_REPLAY_EXTENSION_KEYS = frozenset(
    {"usage", "finish_reason", "reasoning", "native_vision_fallback", "deepseek"}
)


def replay_provider_data(extensions: Any) -> dict[str, Any] | None:
    """挑出「下一轮必须原样回传」的 provider 数据（Anthropic 的签名思考块就靠它）。

    返回 ``None`` 表示这份响应没有需要随历史带走的 provider 专有数据，调用方不必
    在 session 里留下一条空壳。
    """
    if not isinstance(extensions, dict):
        return None
    kept = {
        str(key): value
        for key, value in extensions.items()
        if str(key) not in _NON_REPLAY_EXTENSION_KEYS and value
    }
    return kept or None


def reasoning_fields(
    text: Any = None, redacted: Any = None, *, provider: str = ""
) -> dict[str, str] | None:
    """组装中立载体（空内容返回 ``None``，不产生空壳字段）。"""
    fields: dict[str, str] = {}
    if isinstance(text, str) and text:
        fields["text"] = text
    if isinstance(redacted, str) and redacted:
        fields["redacted"] = redacted
    if not fields:
        return None
    if provider:
        fields["provider"] = str(provider)
    return fields


def extract_reasoning(extensions: Any) -> tuple[str | None, str | None]:
    """从消息的 ``extensions`` 取出 ``(reasoning_content, redacted_reasoning_content)``。

    读取顺序：中立载体 → provider 命名空间（DeepSeek 的历史落点 / Anthropic 的 thinking）→
    顶层兼容键。任何一层命中就返回，避免「生产方写嵌套、消费方读顶层」那类静默丢值。
    """
    if not isinstance(extensions, dict):
        return None, None
    text: str | None = None
    redacted: str | None = None

    canonical = extensions.get(REASONING_KEY)
    if isinstance(canonical, dict):
        text = _text(canonical.get("text"))
        redacted = _text(canonical.get("redacted")) or _text(
            canonical.get("redacted_reasoning_content")
        )

    if not text:
        deepseek = extensions.get("deepseek")
        if isinstance(deepseek, dict):
            text = _text(deepseek.get("reasoning_content"))

    if not text:
        anthropic = extensions.get("anthropic")
        if isinstance(anthropic, dict):
            text = _text(anthropic.get("thinking"))

    if not text:
        text = _text(extensions.get("reasoning_content"))

    if not redacted:
        redacted = _text(extensions.get("redacted_reasoning_content"))

    return text, redacted


def with_reasoning(
    extensions: Any,
    *,
    text: Any = None,
    redacted: Any = None,
    provider: str = "",
) -> dict[str, Any]:
    """把思考写进 ``extensions`` 的**副本**（不改写调用方持有的 dict）。

    已有中立载体时做增量合并，保持 provider 命名空间与其它旁路字段原样。
    """
    base: dict[str, Any] = dict(extensions) if isinstance(extensions, dict) else {}
    extra = reasoning_fields(text, redacted, provider=provider)
    if extra is None:
        return base
    existing = base.get(REASONING_KEY)
    merged = dict(existing) if isinstance(existing, dict) else {}
    for key, value in extra.items():
        # 已有值不被覆盖（同一段思考只补没写过的字段）；provider 总是取最新
        if value and not merged.get(key):
            merged[key] = value
    # provider 字段总是最新的：读方靠它判断该走哪条回放落点
    if provider:
        merged["provider"] = str(provider)
    base[REASONING_KEY] = merged
    return base
