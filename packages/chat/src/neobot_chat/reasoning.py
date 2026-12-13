"""DeepSeek 推理强度（``reasoning_effort``）的档位映射 —— 运行时唯一实现。

DeepSeek Chat Completions 的 ``reasoning_effort`` 接受 ``low`` / ``high`` / ``max``；
更细的档位（``minimal`` / ``medium`` / ``xhigh``）由 NeoBot 在客户端按官方映射表归并后
下发。映射表放在 chat 包而不是应用层，是因为 provider 与服务端协议直接相关：配置层
（``neobot_app.config.reasoning_effort``）只负责把配置值喂进来，两边共用同一份实现，
避免此前「配置层与 provider 各写一份、一起漂移」的问题。

历史的配置迁移表（``config/migrations.py`` 的 ``_LEGACY_EFFORT_TO_TOP_LEVEL``）是
**冻结的**：它描述旧版本升级时的语义，不随运行时映射同步。
"""

from __future__ import annotations

from typing import Any

#: DeepSeek 官方真正接受的档位（对齐 <https://api-docs.deepseek.com/zh-cn/guides/thinking_mode/>）
DEEPSEEK_EFFORTS: tuple[str, ...] = ("low", "high", "max")

#: 请求传入值 → 实际下发值。除 ``none`` 外与官方映射表一致；``none`` 官方没有该档位
#: （关闭思考用 ``thinking.type = disabled``），这里按产品约定归到最低档 ``low``。
#: ``ultra`` 不在 NeoBot 提供的档位里，故不映射。
DEEPSEEK_EFFORT_MAP: dict[str, str] = {
    "none": "low",
    "minimal": "low",
    "low": "low",
    "medium": "high",
    "high": "high",
    "xhigh": "high",
    "max": "max",
}


def deepseek_effective_effort(value: Any) -> str | None:
    """把任意档位归并成 DeepSeek 真正能下发的 low / high / max；未知值返回 None。"""
    return DEEPSEEK_EFFORT_MAP.get(str(value or "").strip().casefold())
