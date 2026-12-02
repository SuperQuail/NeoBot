## 独立评审：PR #365 移除下播推送里的直播间链接

**结论：需修改**（1 个阻断项；核心需求已满足：官方/OneBot 下播都不再出现 `live.bilibili.com`，开播路径与 `/直播状态` 行为未变）

### 阻断项

**1. `_send_image` 只认异常、不认 `failed` 返回值，下播兜底在最可能的失败模式下不触发**

- `app/src/neobot_app/builtin_plugins/streaming_parser/notify.py:415-426`：`_send_image` 只要 `ctx.send_image` 不抛异常就 `return True`；`notify.py:241-255` 用这个返回值决定是否补纯文本。
- 但官方适配器发送失败是**返回** `SendMsgResponse(status="failed")`、不抛异常（`packages/adapter/src/neobot_adapter/official/send.py:619-627` 的 `_fail`；通道切换/选路失败同样如此，`packages/adapter/src/neobot_adapter/switchable.py:409-414`）。
- 实测（临时探针，已删除）：下播卡片发送返回 `status="failed"` 时，消息序列只有 `['image']`，一条文本都没有 → 通知静默丢失。这与 PR 正文/文档“卡片没发出去时补一条不含链接的纯文本”不符，而这正是官方 proactive 推送最可能遇到的失败方式。
- 同一文件的 `_send_tuwen` 已有正确写法（`notify.py:344` 检查 `result.status == "failed"`），照抄即可：
  ```python
  result = await self._ctx.send_image(...)
  if getattr(result, "status", None) == "failed":
      log_at(self._logger, "warning", ...)
      return False
  ```
- 另请补一个用例：`ctx.send_image` 返回 `failed`（或抛异常）时下播仍补文本且不含链接。抛异常的路径实测是好的，但目前没有测试覆盖“发送失败”这条分支——PR 正文把它和渲染失败并列宣称，测试只覆盖了后者。

### 非阻断建议

2. `notify.py:1` 模块 docstring 第一行仍写“开播/下播通知：渲染卡片图片 -> 官方图文卡片（或 OneBot 链接文本）”，与下播新行为不一致（下方矩阵和类 docstring 已改）。
3. 下播 AI 回复（默认 `default_ai_reply_live_end=False`，`config.py:32`）的提示词仍带链接：`build_agent_prompt`，`notify.py:143`。开启该开关的群，模型仍可能复述 `live.bilibili.com`。若需求按字面理解，建议下播分支去掉链接或在文档点明。
4. `.changes/streaming-parser-offline-no-link.md` 缺文件末尾换行（历史变更记录都带），小 nit。

### 真跑记录（本机，worktree feat/offline-no-link @ 45a19398）

| 命令 | 结果 |
|---|---|
| `uv run ruff check .` | All checks passed!（exit 0） |
| `uv run pytest app/src/neobot_app/builtin_plugins/streaming_parser/tests -q` | 306 collected，全部通过，exit 0 |
| `uv run pytest app/tests/modules/builtin_plugins/test_streaming_manual.py -q` | 8 passed，exit 0 |
| `python scripts/flow/check_flow_diagrams.py --strict-drift` | 阻断 0，1 条存量 WARN（00-overview 节点 43>40），exit 0 |
| `python scripts/check_pr_size.py --base main --head HEAD` | 通过，exit 0；3 条 warning 指向的文件不在本 PR diff 内（本地 `main` 与 `origin/main` 已分叉：`c7824a64` vs `e30a47b1`；按 `origin/main` 计本 PR 为 4 files +89/−23） |

**变异测试（测试有牙）**：`git checkout origin/main -- notify.py` 后跑新增用例 → 3 failed（官方下播多了 `message`、OneBot 多了 `text`、兜底文本变成纯链接）；`git checkout HEAD -- notify.py` 后 → 3 passed。

**边界实证**（临时探针，跑完已删，worktree 现仅 `.review/` 未跟踪）：

- `/直播状态` 未开播房间（官方）：`ctx.events == ['image','message']`，图文卡片 `url == https://live.bilibili.com/10`、标题“甲 未开播” → 仍两条。
- `push_live_end=False`：0 条消息。
- 下播渲染失败：1 条纯文本，含“下播了”、不含 `live.bilibili.com`。
- 下播发送抛异常：1 条纯文本，不含链接。
- 下播发送返回 failed：只有 `['image']`、无文本（见阻断项）。
- 下播 AI 回复：默认关；显式开启后仍触发 1 次（提示词内仍带链接）。
- 开播路径：diff 仅把第二条消息包进 `if is_live`、并把 `_send_image` 的返回值存到 `card_sent`，发送顺序与内容逐字未变；现有开播用例（图文卡片、OneBot 链接文本、渲染失败、图文失败回退）全部通过。
