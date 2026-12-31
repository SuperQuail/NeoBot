---
type: fix
scope: emoji
packages:
  python@neobot-app: patch
---

修复表情包安全文件名生成中 `uuid4` 在分支内延迟导入、空 stem 回退路径可能 `NameError` 的问题：将 `from uuid import uuid4` 移到 `_safe_emoji_file_name` 函数开头。
