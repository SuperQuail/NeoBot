"""管线层缓存命中率仿真的观测与驱动：记录请求、算前缀命中率、推事件跑管线。

``test_cache_hit_pipeline_simulation.py`` 的第二个测试支持模块（不以 ``test_`` 开头，
不会被 pytest 收集）。替身与工厂见 ``cache_pipeline_sim_support.py``。

量什么
------
把仓库**真实**的回复管线跑起来——提示词装配 → Agno session 历史回放 → provider 请求——
逐轮记录真正发给模型的请求（工具定义 + system + 消息序列），对相邻两次请求算最长公共前缀
（LCP）：``hit_i = LCP / len(prompt_i)``。序列化顺序与真实请求一致（工具表在最前），
所以工具表一变，后面的 system 与全部历史都要重算。

脚本化假 provider
-----------------
同一个 provider 会承接三类调用（与真实部署一致）：

* 主对话请求：按触发消息里的 ``TRIGGER::KIND::id`` 标记走逐步骤脚本，真实调用
  发送 / 技能加载 / 模拟技能工具 / wait / 管理工具等；
* 自动审查请求（system 是 tool reviewer）：返回模拟的 JSON 审查结论（放行）；
* 压缩总结请求（system 是压缩指令）：返回模拟的历史摘要正文（每次内容都不同）。

只有主对话请求计入前缀命中率（真实部署里辅助调用走不同的 Magpie caller 分组）。
"""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any, Sequence

from neobot_app.message.queue import MessageQueue
from neobot_app.reply.orchestrator import ReplyOrchestrator

from .cache_pipeline_sim_support import (
    QUEUE_KEY,
    _group_message,
    _make_decision,
    _speaker_id,
)

_TRIGGER_PATTERN = re.compile(r"TRIGGER::(CHAT|TOOLS|CANCEL)::(\d+)")


# ── 观测：请求序列 → 前缀命中率 ────────────────────────────────────


def _serialize_message(message: dict) -> str:
    """一条请求消息 → 参与前缀比对的文本。"""
    payload = {
        "role": message.get("role"),
        "content": message.get("content"),
        "tool_calls": message.get("tool_calls"),
        "tool_call_id": message.get("tool_call_id"),
        "name": message.get("name"),
    }
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)


def _serialize_request(messages: Sequence[dict], tools: Any) -> str:
    """一次 provider 请求 → 可比较的「提示词文本」。

    顺序与真实请求一致：工具定义（请求最前面）+ 每条消息（system 在位置 0）。
    """
    parts = [json.dumps(tools, ensure_ascii=False, sort_keys=True, default=str)]
    parts.extend(_serialize_message(message) for message in messages)
    return "\n".join(parts)


def _lcp_length(left: str, right: str) -> int:
    """两个字符串的最长公共前缀长度（字符数）。"""
    limit = min(len(left), len(right))
    index = 0
    while index < limit and left[index] == right[index]:
        index += 1
    return index


def _lcp_report(prompts: Sequence[str]) -> list[dict[str, Any]]:
    """相邻两次请求的前缀比对结果（首条是冷启动，没有前一条）。"""
    rounds: list[dict[str, Any]] = []
    for index in range(1, len(prompts)):
        previous, current = prompts[index - 1], prompts[index]
        shared = _lcp_length(previous, current)
        rounds.append(
            {
                "round": index,
                "lcp": shared,
                "length": len(current),
                "hit": shared / max(1, len(current)),
                #: 上一轮请求整体是本轮请求的前缀 = 纯追加（前缀缓存最理想的状态）
                "pure_append": shared == len(previous),
            }
        )
    return rounds


def _print_rounds(name: str, rounds: Sequence[dict[str, Any]]) -> None:
    """把每轮命中率打出来（``pytest -s`` 可见；失败时断言消息里也带着）。"""
    hits = " ".join(f"{item['hit']:.3f}" for item in rounds)
    appends = "".join("+" if item["pure_append"] else "-" for item in rounds)
    print(f"\n[{name}] 命中率: {hits}")
    print(f"[{name}] 纯追加: {appends}")
    print(f"[{name}] 请求长度: {' '.join(str(item['length']) for item in rounds)}")


def _hits(rounds: Sequence[dict[str, Any]]) -> list[float]:
    return [item["hit"] for item in rounds]


# ── 假 provider ────────────────────────────────────────────────────


def _tool_call(call_id: str, name: str, args: dict) -> dict:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
    }


def _last_tool_content(messages: Sequence[dict]) -> str:
    for message in reversed(messages):
        if message.get("role") == "tool":
            return str(message.get("content") or "")
    return ""


class _ScriptedProvider:
    """记录请求并按脚本作答的假 provider（主对话 + 审查 + 压缩）。"""

    model = "sim-model"
    registered_key = ""
    max_tokens = 10000

    def __init__(self, *, queue: MessageQueue | None = None) -> None:
        self.queue = queue
        #: 模型上下文窗口：默认极大（不触发阈值），用例可 ``arm_context_rewrite`` 临时压小
        self.context_window = 1_000_000
        #: 主对话请求快照：{"index", "prompt", "messages", "tools"}
        self.requests: list[dict[str, Any]] = []
        #: 辅助模型调用（审查 / 压缩）记录
        self.aux_calls: list[dict[str, Any]] = []
        self.review_calls = 0
        self.compact_calls = 0
        self._steps: dict[str, int] = {}
        self._armed_context_rewrite = False
        self._wait_message_id = 900000
        #: 让「历史滚动压缩」失败一段时间：淘汰条目未被总结覆盖，重建时会被补回渲染
        #: （模拟真实部署里压缩超时/失败后队列继续堆积的窗口）
        self.fail_history_compaction = False

    # ── 用例控制 ──

    def arm_context_rewrite(self) -> None:
        """把上下文窗口临时压到下阈值附近：下一次模型调用前触发自动压缩链。"""
        self.context_window = 900
        self._armed_context_rewrite = True

    @property
    def prompts(self) -> list[str]:
        return [request["prompt"] for request in self.requests]

    def rounds(self) -> list[dict[str, Any]]:
        return _lcp_report(self.prompts)

    def tool_contents(self) -> list[str]:
        """所有主对话请求里出现过的 tool 回执正文（用于断言模拟工具真的执行过）。"""
        texts: list[str] = []
        for request in self.requests:
            for message in request["messages"]:
                if message.get("role") == "tool":
                    texts.append(str(message.get("content") or ""))
        return texts

    # ── 模型调用入口 ──

    async def chat(self, messages, tools=None):
        snapshot = list(messages)
        system_text = str(snapshot[0].get("content") or "") if snapshot else ""

        if system_text.startswith("你是 NEOBOT tool reviewer"):
            self.review_calls += 1
            self.aux_calls.append({"kind": "review", "messages": snapshot})
            return {
                "role": "assistant",
                "content": json.dumps(
                    {
                        "decision": "allow",
                        "reason": "模拟审查通过：没有明确风险",
                        "risk": "high",
                        "category": "other",
                    },
                    ensure_ascii=False,
                ),
            }

        if system_text.startswith("You compact conversation history"):
            self.compact_calls += 1
            user_content = str(snapshot[-1].get("content") or "") if snapshot else ""
            is_context_compaction = "Conversation to compact:" in user_content
            if self.fail_history_compaction and not is_context_compaction:
                self.aux_calls.append({"kind": "compact_failed", "messages": snapshot})
                return {"role": "assistant", "content": ""}
            self.aux_calls.append({"kind": "compact", "messages": snapshot})
            if self._armed_context_rewrite:
                # 只压一次：同一次自动压缩链里后续调用（如完整总结）继续正常应答
                self.context_window = 1_000_000
                self._armed_context_rewrite = False
            number = self.compact_calls
            return {
                "role": "assistant",
                "content": (
                    "## Primary Request and Intent\n"
                    f"- 模拟压缩摘要（第 {number} 版）：保留群聊、工具调用与前缀缓存要点。\n"
                    "## Current Work\n"
                    "- 正在仿真缓存命中率与自动压缩。"
                ),
            }

        index = len(self.requests)
        self.requests.append(
            {
                "index": index,
                "prompt": _serialize_request(snapshot, tools),
                "messages": snapshot,
                "tools": tools,
            }
        )
        return self._scripted_response(snapshot, index)

    async def close(self):
        pass

    # ── 脚本 ──

    @staticmethod
    def _trigger(snapshot: Sequence[dict]) -> str:
        for message in reversed(snapshot):
            if message.get("role") != "user":
                continue
            match = _TRIGGER_PATTERN.search(str(message.get("content") or ""))
            if match:
                return f"{match.group(1)}:{match.group(2)}"
        return "CHAT:0"

    def _scripted_response(self, snapshot: list[dict], index: int) -> dict:
        trigger = self._trigger(snapshot)
        step = self._steps.get(trigger, 0)
        self._steps[trigger] = step + 1
        kind = trigger.split(":", 1)[0]

        if kind == "CANCEL":
            if step == 0:
                return self._call(index, "cancel", {"reason": "仿真：这条不需要回复"})
            return {"role": "assistant", "content": "（本轮已回复）"}

        if kind == "TOOLS":
            if step == 0:
                return self._call(
                    index,
                    "skills__load_tools",
                    {"skills": ["sim_deferred", "sim_search"]},
                )
            if step == 1:
                return self._call(index, "sim_deferred__work", {"task": "整理群聊要点"})
            if step == 2:
                return self._call(index, "sim_search__query", {"query": "前缀缓存命中率"})
            if step == 3:
                asyncio.create_task(self._push_during_wait())
                return self._call(index, "wait", {"seconds": 1})
            if step == 4:
                return self._call(index, "manage_willing_config", {"action": "get"})
            if step == 5:
                return self._call(index, "send_reply", {"text": "工具流程完成，结果已整理"})
            if step == 6:
                return self._call(
                    index,
                    "send_reply",
                    {"segments": ["工具流程完成", "结果已经整理好"]},
                )
            return {"role": "assistant", "content": "（本轮已回复）"}

        # 常规聊天：第一次 send_reply 会因 ai_reply_check 收到 review_required，
        # 然后带 segments 复述确认（与真实模型收到的提示一致）。
        if step == 0:
            return self._call(index, "send_reply", {"text": f"收到群友消息（{trigger}）"})
        if step == 1 and "review_required" in _last_tool_content(snapshot):
            return self._call(
                index,
                "send_reply",
                {"segments": [f"收到群友消息（{trigger}）"]},
            )
        if step == 1:
            return {"role": "assistant", "content": "（本轮已回复）"}
        return {"role": "assistant", "content": "（本轮已回复）"}

    @staticmethod
    def _call(index: int, name: str, args: dict) -> dict:
        return {
            "role": "assistant",
            "content": "",
            "tool_calls": [_tool_call(f"sim-{index}-{name}", name, args)],
        }

    async def _push_during_wait(self) -> None:
        """wait 工具执行期间推一条新群消息进队列（真实等待期间别人发言）。"""
        await asyncio.sleep(0.05)
        if self.queue is None:
            return
        self._wait_message_id += 1
        message_id = self._wait_message_id
        self.queue.push(
            QUEUE_KEY,
            _group_message(
                message_id,
                f"等待期间新到达的消息 {message_id}",
                user_id=_speaker_id(message_id),
            ),
            occurred_at=1_700_100_000 + message_id,
        )


# ── 驱动：一条事件 = 一条管线 ──────────────────────────────────────


async def _run_event(
    orch: ReplyOrchestrator,
    queue: MessageQueue,
    message_id: int,
    text: str | None = None,
) -> None:
    """推一条群消息进队列并跑完一整次回复事件（一个事件 = 一条管线）。"""
    queue.push(
        QUEUE_KEY,
        _group_message(
            message_id,
            text if text is not None else f"msg#{message_id:04d}",
            user_id=_speaker_id(message_id),
        ),
        occurred_at=1_700_000_000 + message_id,
    )
    event = orch.start_reply(
        message=queue.entries(QUEUE_KEY)[-1].message,
        queue=queue,
        queue_key=QUEUE_KEY,
        decision=_make_decision(),
        skip_cooldown=True,
    )
    assert event is not None, "管线应当被创建（未被并发去重 / 冷却拦住）"
    task = next(task for task in orch._tasks if task.get_name() == f"reply:{event.event_id}")
    await asyncio.wait_for(task, timeout=30)


def _install_no_suspend(monkeypatch) -> None:
    """挂起等待立刻「静默超时」：一个事件 = 一条管线，下一事件走重建点。"""

    async def _no_suspend(queue, queue_copy, queue_key):
        return [], "", None

    monkeypatch.setattr(ReplyOrchestrator, "_suspend_group_chat", staticmethod(_no_suspend))


def _spy_trims(monkeypatch, provider: _ScriptedProvider) -> list[tuple[int, int]]:
    """记录每次 ``trim_history`` 实际裁掉的条数（附带当时的请求序号）。"""
    from neobot_app.reply.agno_adapter.session import AgnoSessionStore

    trims: list[tuple[int, int]] = []
    original = AgnoSessionStore.trim_history

    async def _spy(self, session_id, *, max_messages=None):
        removed = await original(self, session_id, max_messages=max_messages)
        if removed:
            trims.append((len(provider.requests), removed))
        return removed

    monkeypatch.setattr(AgnoSessionStore, "trim_history", _spy)
    return trims
