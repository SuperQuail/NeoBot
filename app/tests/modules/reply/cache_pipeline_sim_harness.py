"""管线层缓存命中率仿真的观测与驱动：记录请求、算前缀命中率、推事件跑管线。

``test_cache_hit_pipeline_simulation.py`` 的第二个测试支持模块（不以 ``test_`` 开头，
不会被 pytest 收集）。替身与工厂见 ``cache_pipeline_sim_support.py``。

量什么
------
把仓库**真实**的回复管线跑起来——提示词装配 → Agno session 历史回放 → provider 请求——
逐轮记录真正发给模型的请求（工具定义 + system + 消息序列），对相邻两次请求算最长公共前缀
（LCP）：``hit_i = LCP / len(prompt_i)``。序列化顺序与真实请求一致（工具表在最前），
所以工具表一变，后面的 system 与全部历史都要重算——这正是「工具表变化的代价」要量化的东西。

一条旁证（已修复，见 fix(29)）
------------------------------
重建点上，队列渲染出来的自身发言历史（tool 结果文本是「你通过 send_reply（群 X）发送了：…」
这样的注记）与 Agno 会话里存的那条工具结果（``{"ok": true, "sent_count": …, "parts": …}``）
正文不同。修复前 ``known_prefix`` 会从第一条自身发言起失配 → 之后的窗口会被再发一次
（不打断前缀缓存但请求逐轮变胖，10 个事件从 9.2K 涨到 41.6K 字符，还会把重复的
tool_call_id 写进会话触发上游 400）；现在工具消息/带 tool_calls 的 assistant 按
调用 id 对齐指纹，不再受正文渲染差异影响。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Iterable, Sequence

from neobot_app.message.queue import MessageQueue
from neobot_app.reply.orchestrator import ReplyOrchestrator

from .cache_pipeline_sim_support import (
    QUEUE_KEY,
    _group_message,
    _make_decision,
    _make_orchestrator,
    _make_queue,
    _speaker_id,
)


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


def _last_assistant_replied(messages: Sequence[dict]) -> bool:
    """模型最近一条 assistant 消息是不是「发言工具调用」（本轮已经发过言）。

    只看**最后一条** assistant：会话里更早的发言属于之前的轮次，拿它当「本轮已回复」
    会让模型从第二轮起再也不说话（真实的模型也只看自己刚做了什么）。
    """
    for message in reversed(messages):
        if message.get("role") != "assistant":
            continue
        names = [
            str(((call or {}).get("function") or {}).get("name") or "")
            for call in (message.get("tool_calls") or [])
        ]
        return any(name in {"send_reply", "speak", "send_long_reply"} for name in names)
    return False


class _SimProvider:
    """记录请求、按「本轮是否已发言」作答的假 provider。

    - 本轮还没发言 → 调用 ``send_reply``（真实群聊里模型唯一合法的发言路径）；
    - 本轮已发言 → 返回纯文本收束（不调用工具），外层循环随之结束本次事件；
    - ``load_skills_at`` 指定的请求序号改为调用 ``skills__load_tools``（按需加载技能）。
    """

    model = "sim-model"
    registered_key = ""
    max_tokens = 10000

    def __init__(self, *, load_skills_at: Iterable[int] = ()) -> None:
        self._load_skills_at = set(load_skills_at)
        #: 每次 ``chat`` 的请求快照：{"prompt", "messages", "tools"}
        self.requests: list[dict[str, Any]] = []

    async def chat(self, messages, tools=None):
        snapshot = list(messages)
        index = len(self.requests)
        self.requests.append(
            {
                "index": index,
                "prompt": _serialize_request(snapshot, tools),
                "messages": snapshot,
                "tools": tools,
            }
        )
        if index in self._load_skills_at:
            return {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    _tool_call(
                        f"sim-load-{index}", "skills__load_tools", {"skills": ["sim_deferred"]}
                    )
                ],
            }
        if _last_assistant_replied(snapshot):
            return {"role": "assistant", "content": "（本轮已回复）"}
        return {
            "role": "assistant",
            "content": "",
            "tool_calls": [_tool_call(f"sim-reply-{index}", "send_reply", {"text": f"第{index}次回复"})],
        }

    async def close(self):
        pass

    # ── 观测辅助 ──
    @property
    def prompts(self) -> list[str]:
        return [request["prompt"] for request in self.requests]

    def rounds(self) -> list[dict[str, Any]]:
        return _lcp_report(self.prompts)


# ── 驱动：一条事件 = 一条管线 ──────────────────────────────────────


async def _run_event(orch: ReplyOrchestrator, queue: MessageQueue, message_id: int) -> None:
    """推一条群消息进队列并跑完一整次回复事件（一个事件 = 一条管线）。"""
    queue.push(
        QUEUE_KEY,
        _group_message(
            message_id, f"msg#{message_id:04d}", user_id=_speaker_id(message_id)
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


async def _simulate(
    monkeypatch,
    *,
    events: int,
    warmup: int = 0,
    provider: _SimProvider | None = None,
    skill_manager: Any = None,
    between_events=None,
    history_cap: int | None = None,
) -> tuple[_SimProvider, list[dict[str, Any]], dict[int, int], list[int]]:
    """跑 N 个事件，返回 (provider, 每轮前缀比对, 裁剪记录, 每个事件的起始请求序号)。

    ``warmup`` 条消息先压进队列（群里本来就在聊，Bot 只是被后来的一条消息触发）：
    真实会话重建时队列窗口里已经有历史，请求的「底」不是空的。
    """
    if history_cap is not None:
        monkeypatch.setenv("NEOBOT_AGNO_HISTORY_MESSAGES", str(history_cap))
    _install_no_suspend(monkeypatch)
    provider = provider or _SimProvider()
    orch = _make_orchestrator(provider, skill_manager=skill_manager)
    queue = _make_queue()
    for index in range(warmup):
        message_id = index + 1
        queue.push(
            QUEUE_KEY,
            _group_message(
                message_id, f"msg#{message_id:04d}", user_id=_speaker_id(message_id)
            ),
            occurred_at=1_700_000_000 + message_id,
        )

    trims: dict[int, int] = {}
    if history_cap is not None:
        from neobot_app.reply.agno_adapter.session import AgnoSessionStore

        original = AgnoSessionStore.trim_history

        async def _spy(self, session_id, *, max_messages=None):
            removed = await original(self, session_id, max_messages=max_messages)
            if removed:
                trims[len(provider.requests)] = removed
            return removed

        monkeypatch.setattr(AgnoSessionStore, "trim_history", _spy)

    starts: list[int] = []
    try:
        for step in range(1, events + 1):
            message_id = warmup + step
            starts.append(len(provider.requests))
            await _run_event(orch, queue, message_id)
            if between_events is not None:
                between_events(step, orch, queue)
        return provider, provider.rounds(), trims, starts
    finally:
        await orch.shutdown()
