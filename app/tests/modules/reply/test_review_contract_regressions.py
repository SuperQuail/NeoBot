"""审核契约回归：``status=review_required`` 之后必须显式再发、审批不误暂停、凭据可读。

执行器不再持有隐式待审状态，模型只能靠回执里的 ``review_required`` 与 ``segments``
决定发不发；审批走 Agno ``requires_confirmation`` + ``RunRequirement`` 续跑；
凭据类工具（``credential__*``）的拒绝必须在工具循环里保持可读、可继续。
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from neobot_app.reply.agno_adapter.tools import AgnoToolBridge
from neobot_app.reply.agno_adapter.turn import run_agno_turn
from neobot_app.reply.tools import ReplyToolExecutor
from neobot_app.skills.base import SkillManager
from neobot_app.skills.credential_skill import CredentialSkill

DRAFT = "你好呀，今天过得怎么样。我们出去玩吧。"


async def _never_called(**_kwargs):
    raise AssertionError("send_reply handler must not be called")


def _executor(**overrides) -> ReplyToolExecutor:
    overrides.setdefault("send_reply_handler", _never_called)
    return ReplyToolExecutor(**overrides)


# ── 1. auto review 全链路 ────────────────────────────────────────────


async def test_full_check_returns_review_required_without_sending():
    send = AsyncMock(return_value=True)
    executor = ReplyToolExecutor(
        send_reply_handler=send, cancel_handler=AsyncMock(), ai_reply_check=True
    )

    review = json.loads(await executor.execute("send_reply", {"text": DRAFT}))

    assert review["ok"] is False
    assert review["status"] == "review_required"
    assert review["reason"] == "auto_split"
    assert review["original_text"] == DRAFT
    assert review["messages"] and len(review["messages"]) > 1
    assert review["fallback_used"] is False
    assert "暂未发送" in review["next"]
    send.assert_not_awaited()


async def test_review_required_then_segments_is_the_only_way_out():
    """回执里给出的 messages 回传成 segments 才发送；只回 text 会再进一次审核。"""
    send = AsyncMock(return_value=True)
    executor = ReplyToolExecutor(
        send_reply_handler=send, cancel_handler=AsyncMock(), ai_reply_check=True
    )

    review = json.loads(await executor.execute("send_reply", {"text": DRAFT}))
    again = json.loads(await executor.execute("send_reply", {"text": DRAFT}))
    assert again["status"] == "review_required"
    send.assert_not_awaited()

    receipt = json.loads(
        await executor.execute("send_reply", {"text": DRAFT, "segments": review["messages"]})
    )
    assert receipt["ok"] is True
    assert receipt["sent_count"] == len(review["messages"])
    assert [part["text"] for part in receipt["parts"]] == review["messages"]
    send.assert_awaited_once()
    assert list(send.await_args.kwargs["segments"]) == review["messages"]


async def test_rejected_review_never_sends():
    """拒绝/取消：不发送任何内容，且 cancel 只生效一次。"""
    send = AsyncMock(return_value=True)
    cancel = AsyncMock()
    executor = ReplyToolExecutor(
        send_reply_handler=send, cancel_handler=cancel, ai_reply_check=True
    )

    review = json.loads(await executor.execute("send_reply", {"text": DRAFT}))
    assert review["status"] == "review_required"
    result = await executor.execute("cancel", {"reason": "审核后决定不回"})

    assert result.startswith("回复已取消")
    cancel.assert_awaited_once()
    send.assert_not_awaited()


async def test_lightweight_check_only_fires_on_fallback():
    """轻量检查只在「超限被替换成默认回复」时触发，正常分条直接发送。"""
    send = AsyncMock(return_value=True)
    executor = ReplyToolExecutor(
        send_reply_handler=send,
        ai_reply_check=False,
        ai_reply_check_lightweight=True,
        long_reply_max_sentence_count=4,
    )

    # 正常文本：轻量检查不拦，直接发送。
    receipt = json.loads(await executor.execute("send_reply", {"text": "你好"}))
    assert receipt["ok"] is True
    assert send.await_count == 1

    # 超限触发 fallback：轻量检查把关，回执是 review_required 且标出 fallback。
    long_text = "".join(f"第{i}句。" for i in range(1, 16))
    review = json.loads(await executor.execute("send_reply", {"text": long_text}))
    assert review["status"] == "review_required"
    assert review["fallback_used"] is True
    assert review["reason"]
    assert "已触发默认回复替换" in review["next"]
    assert "send_long_reply" in review["next"]
    assert send.await_count == 1


async def test_lightweight_check_can_be_satisfied_by_segments_over_limit():
    """轻量检查的回执同样可以用 segments 明确放行（默认回复整段直发）。"""
    send = AsyncMock(return_value=True)
    executor = ReplyToolExecutor(
        send_reply_handler=send,
        ai_reply_check=False,
        ai_reply_check_lightweight=True,
        long_reply_max_sentence_count=4,
    )
    long_text = "".join(f"第{i}句。" for i in range(1, 16))

    review = json.loads(await executor.execute("send_reply", {"text": long_text}))
    receipt = json.loads(
        await executor.execute(
            "send_reply",
            {"text": long_text, "segments": [{"text": review["messages"][0], "raw": True}]},
        )
    )

    assert receipt["ok"] is True
    assert send.await_count == 1
    assert list(send.await_args.kwargs["segments"]) == [review["messages"][0]]


async def test_regenerate_intercept_stays_when_lightweight_off():
    """lightweight 关闭 + regenerate 开启：超限直接拦截，不进入审核。"""
    executor = _executor(
        ai_reply_check=False,
        ai_reply_check_lightweight=False,
        enable_ai_reply_regenerate=True,
        long_reply_max_sentence_count=4,
    )

    result = await executor.execute(
        "send_reply", {"text": "".join(f"第{i}句。" for i in range(1, 16))}
    )

    assert result.startswith("回复被拦截：")
    assert "review_required" not in result


async def test_split_preview_is_reusable_after_review():
    """split_reply 的预览与审核回执的 messages 一致，回传后不再二次切分。"""
    send = AsyncMock(return_value=True)
    executor = ReplyToolExecutor(
        send_reply_handler=send, cancel_handler=AsyncMock(), ai_reply_check=True
    )

    preview = json.loads(await executor.execute("split_reply", {"text": DRAFT}))
    receipt = json.loads(
        await executor.execute(
            "send_reply", {"text": DRAFT, "segments": preview["messages"]}
        )
    )

    assert receipt["ok"] is True
    assert list(send.await_args.kwargs["segments"]) == preview["messages"]


# ── 2. 凭据：权限拒绝可读、不误暂停、不吞异常 ───────────────────────


def _credential_executor(manager) -> ReplyToolExecutor:
    skills = SkillManager()
    skills.register(CredentialSkill(manager))
    return ReplyToolExecutor(
        skill_manager=skills,
        send_reply_handler=AsyncMock(return_value=True),
        conv_kind="group",
        conv_id="888888",
        current_user_id=30001,
    )


async def test_credential_tools_are_offered_and_readable():
    manager = SimpleNamespace(
        create=lambda **_kwargs: SimpleNamespace(
            code="CODE-1",
            action="kick",
            cred_type="one_time",
            duration_minutes=None,
            status="pending",
        ),
        list=lambda **_kwargs: [],
    )
    executor = _credential_executor(manager)
    names = {item["function"]["name"] for item in executor.definitions()}
    assert {"credential__request", "credential__check"} <= names

    granted = json.loads(await executor.execute("credential__request", {"action": "kick"}))
    assert granted["ok"] is True
    assert granted["code"] == "CODE-1"
    assert "发送" in granted["message"]

    status = json.loads(await executor.execute("credential__check", {}))
    assert status == {"ok": True, "items": []}


async def test_credential_failure_is_returned_as_text_not_raised():
    """凭据后端异常不能穿透出工具层（否则 Agno 只看到一条英文失败，模型无从续跑）。"""

    def _boom(**_kwargs):
        raise RuntimeError("db locked")

    executor = _credential_executor(SimpleNamespace(create=_boom, list=lambda **_k: []))
    result = await executor.execute("credential__request", {"action": "kick"})

    assert isinstance(result, str) and result.strip()
    assert "db locked" in result


async def test_credential_denial_never_triggers_approval_pause():
    """凭据类工具即使配置了审批名单之外也必须直通；拒绝以回执形式到达模型。"""
    executor = _credential_executor(
        SimpleNamespace(create=lambda **_k: (_ for _ in ()).throw(ValueError("非法动作")),
                        list=lambda **_k: [])
    )
    executor._approval_required = {"agent_tools__run_code"}
    assert "credential__request" not in executor.approval_required_tools()

    result = await executor.execute("credential__request", {"action": "kick"})
    assert "非法动作" in result


# ── 3. 审批：未配置回调拒绝、配置回调执行一次、致命异常穿透 ─────────


class _ApprovalExecutor:
    def __init__(self, *, approve: bool, resolver: bool = True) -> None:
        self.approve = approve
        self.with_resolver = resolver
        self.executed: list[str] = []
        self.asked: list[str] = []

    def definitions(self):
        return [
            {
                "type": "function",
                "function": {
                    "name": "risky_tool",
                    "description": "needs approval",
                    "parameters": {"type": "object", "properties": {}},
                },
            }
        ]

    def approval_required_tools(self) -> set[str]:
        return {"risky_tool"}

    async def resolve_tool_approval(self, name: str, args: dict):
        self.asked.append(name)
        return (True, "") if self.approve else (False, "管理员拒绝了这次操作")

    async def execute(self, name: str, args: dict):
        self.executed.append(name)
        return "executed"


class _ApprovalProvider:
    model = "approval-contract"
    registered_key = ""

    async def chat(self, messages, tools=None):
        has_tool_result = any(getattr(message, "role", "") == "tool" for message in messages)
        if has_tool_result:
            return {"role": "assistant", "content": "done", "tool_calls": []}
        return {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call-risky",
                    "type": "function",
                    "function": {"name": "risky_tool", "arguments": "{}"},
                }
            ],
        }


def _bridge(executor: _ApprovalExecutor) -> AgnoToolBridge:
    return AgnoToolBridge(
        executor,
        approval_required=frozenset({"risky_tool"}),
        approval_resolver=executor.resolve_tool_approval if executor.with_resolver else None,
    )


def _tool_text(result) -> str:
    return json.dumps(
        [
            str(getattr(message, "content", ""))
            for message in result.messages
            if getattr(message, "role", "") == "tool"
        ],
        ensure_ascii=False,
    )


async def test_tool_without_configured_callback_is_rejected_and_not_executed():
    executor = _ApprovalExecutor(approve=True, resolver=False)
    result = await run_agno_turn(
        provider=_ApprovalProvider(),
        messages=[{"role": "user", "content": "go"}],
        bridge=_bridge(executor),
        max_tool_turns=2,
    )

    assert executor.executed == []
    assert executor.asked == []
    assert "未配置审批回调" in _tool_text(result)


async def test_approved_callback_executes_exactly_once():
    executor = _ApprovalExecutor(approve=True)
    result = await run_agno_turn(
        provider=_ApprovalProvider(),
        messages=[{"role": "user", "content": "go"}],
        bridge=_bridge(executor),
        max_tool_turns=2,
    )

    assert executor.asked == ["risky_tool"]
    assert executor.executed == ["risky_tool"]
    assert "executed" in _tool_text(result)


async def test_failing_callback_is_treated_as_rejection_not_a_dead_turn():
    """审批回调自身异常时按拒绝收场：模型拿到可读回执，工具绝不执行。"""

    class _Broken(_ApprovalExecutor):
        async def resolve_tool_approval(self, name: str, args: dict):
            raise RuntimeError("审批通道断线")

    executor = _Broken(approve=True)
    result = await run_agno_turn(
        provider=_ApprovalProvider(),
        messages=[{"role": "user", "content": "go"}],
        bridge=_bridge(executor),
        max_tool_turns=2,
    )

    assert executor.executed == []
    assert "审批通道断线" in _tool_text(result)


async def test_speech_blocked_pierces_approval_continue():
    """审批放行后工具抛出的致命异常仍要穿透，不被 Agno 当成普通失败。"""
    from neobot_contracts.ports.speaking import SpeechBlocked

    class _Blocking(_ApprovalExecutor):
        async def execute(self, name: str, args: dict):
            raise SpeechBlocked("blocked")

    with pytest.raises(SpeechBlocked):
        await run_agno_turn(
            provider=_ApprovalProvider(),
            messages=[{"role": "user", "content": "go"}],
            bridge=_bridge(_Blocking(approve=True)),
            max_tool_turns=2,
        )


async def test_executor_denies_with_credential_guidance_when_reviewer_missing():
    """执行器层：审查器不可用时拒绝，但把申请凭据的下一步交给模型。"""
    executor = ReplyToolExecutor(approval_required={"send_reply"}, auto_review=False)
    approved, reason = await executor.resolve_tool_approval("send_reply", {})
    assert approved is False
    assert "credential__request" in reason


async def test_executor_auto_review_allows_or_guides_credential():
    class _Reviewer:
        def __init__(self, decision: str) -> None:
            self.decision = decision

        async def chat(self, messages):
            return {
                "role": "assistant",
                "content": '{"decision": "%s", "reason": "测试判定"}' % self.decision,
            }

    allow = ReplyToolExecutor(
        approval_required={"send_reply"},
        reviewer=_Reviewer("allow"),
        auto_review=True,
    )
    assert await allow.resolve_tool_approval("send_reply", {}) == (True, "")

    deny = ReplyToolExecutor(
        approval_required={"send_reply"},
        reviewer=_Reviewer("deny"),
        auto_review=True,
    )
    approved, reason = await deny.resolve_tool_approval("send_reply", {})
    assert approved is False
    assert "自动审查拒绝" in reason
    assert "credential__request" in reason
