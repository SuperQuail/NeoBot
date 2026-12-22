---
type: fix
scope: prompt
packages:
  python@neobot-app: patch
---

提示词模板格式化改为单遍正则替换，模板中的 JSON / 代码示例花括号不再被 `str.format_map` 误判为畸形占位符，消除了 `复杂回复` 等提示词每次渲染都触发的 WARNING。

- `utils/formater.safe_format` 与 `runtime/sleep_service.safe_format` 合并为同一份实现：只替换 `{名字}` 标识符占位符，`{{` / `}}` 转义、未知占位符原样保留、值内花括号不二次替换的约定保持不变；
- 更新 `prompts.toml` 顶部说明与提示词系统文档。
