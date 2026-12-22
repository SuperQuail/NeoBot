"""提示词与文案模板的安全格式化。

与提示词系统约定一致：

- 占位符只认 ``{identifier}``（``[A-Za-z_][A-Za-z0-9_]*``），未提供值的占位符原样保留；
- 模板里缺少某个占位符不报错；
- 畸形花括号（单个、嵌套）不报错，只替换能识别的标识符占位符；
- ``{{`` / ``}}`` 渲染成字面量单层花括号；
- 值里的花括号不会被二次替换。

不使用 ``str.format_map``：提示词模板里常有 JSON / 代码示例（如
``segments:[{"text":"...","raw":true}]``），Python 格式语法会把它们当作
占位符并失败。这里单遍正则替换，只有真正的标识符占位符参与渲染。
"""

from __future__ import annotations

import re
from typing import Any

#: 只匹配标识符占位符；JSON / 代码示例中的花括号不参与替换。
_PLACEHOLDER_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")

#: 双花括号（字面量转义约定）的临时哨兵；本身不含花括号，不会被占位符正则命中。
_NUL = chr(0)
_ESCAPED_OPEN = _NUL + "O" + _NUL
_ESCAPED_CLOSE = _NUL + "C" + _NUL


def safe_format(template: str, **kwargs: Any) -> str:
    """安全地把模板里的 ``{名字}`` 占位符替换为给定值。

    :param template: 包含占位符的字符串，如 ``'群名是{group_name}'``
    :param kwargs: 提供的变量值
    :return: 格式化后的字符串
    """
    text = "" if template is None else str(template)
    text = text.replace("{{", _ESCAPED_OPEN).replace("}}", _ESCAPED_CLOSE)

    def _replace(match: re.Match[str]) -> str:
        key = match.group(1)
        if key not in kwargs:
            return match.group(0)
        value = kwargs[key]
        return "" if value is None else str(value)

    text = _PLACEHOLDER_RE.sub(_replace, text)
    return text.replace(_ESCAPED_OPEN, "{").replace(_ESCAPED_CLOSE, "}")
