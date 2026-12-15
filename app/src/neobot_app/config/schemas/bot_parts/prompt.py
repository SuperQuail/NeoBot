"""提示词板块开关配置段：[prompt_optimizations]。"""

from dataclasses import dataclass, field
from typing import Optional


@dataclass
class PromptOptimizations:
    """全局 cot 提示词板块的启停开关（默认全部开启）。"""

    cot_enabled: Optional[bool] = field(
        default=True,
        metadata={
            "description": "cot 提示词板块总开关：关闭后 system 最前面的整个 <cot>…</cot> "
            "前缀及所有子块均不再注入"
        },
    )
