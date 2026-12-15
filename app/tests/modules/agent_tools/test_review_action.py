"""共享审查实现：safety 分级随 payload 下发，且全仓只有一份 prompt。"""

from __future__ import annotations

import json
from typing import Any

import pytest

from neobot_app.agent_tools.review import review_action


class _Reviewer:
    def __init__(self, decision: str = "allow") -> None:
        self.decision = decision
        self.calls: list[list[dict[str, Any]]] = []

    async def chat(self, messages: list[dict[str, Any]]) -> dict[str, Any]:
        self.calls.append(messages)
        return {"content": json.dumps({"decision": self.decision, "reason": "安全"}, ensure_ascii=False)}


def _user_payload(messages: list[dict[str, Any]]) -> dict[str, Any]:
    user = next(m for m in messages if m["role"] == "user")
    return json.loads(user["content"])


@pytest.mark.asyncio
async def test_safety_is_sent_when_provided() -> None:
    reviewer = _Reviewer("allow")

    allowed, reason, code = await review_action(
        reviewer,
        action="set_group_kick",
        tool_name="onebot__call",
        params={"group_id": 1, "user_id": 2},
        domain="OneBot action",
        safety="red",
    )

    assert (allowed, code) == (True, "")
    assert reason == "安全"
    payload = _user_payload(reviewer.calls[0])
    assert payload["safety"] == "red"
    assert payload["action"] == "set_group_kick"
    assert payload["domain"] == "OneBot action"


@pytest.mark.asyncio
async def test_safety_is_omitted_when_empty() -> None:
    reviewer = _Reviewer("allow")

    await review_action(reviewer, action="agent_execute", tool_name="run_code", params={})

    payload = _user_payload(reviewer.calls[0])
    assert "safety" not in payload
    assert payload["tool"] == "run_code"


@pytest.mark.asyncio
async def test_deny_and_missing_reviewer_keep_error_codes() -> None:
    denied, reason, code = await review_action(_Reviewer("deny"), action="a", safety="red")
    assert (denied, reason, code) == (False, "安全", "AUTO_REVIEW_DENIED")

    missing, _, missing_code = await review_action(None, action="a")
    assert missing is False
    assert missing_code == "AUTO_REVIEW_UNAVAILABLE"


def test_review_rules_live_in_prompt_sections() -> None:
    """审查规则文案的正文在 prompts.toml 分区里，Python 侧只剩 section 缺失时的兜底。

    旧的英文「security reviewer」整段 prompt 已移除：规则独立成提示词区后，全仓
    不应再有任何模块自带一份审查规则副本。
    """
    from pathlib import Path

    root = Path(__file__).resolve().parents[4]
    template = (
        root / "app" / "src" / "neobot_app" / "prompt" / "templates" / "prompts.toml"
    ).read_text(encoding="utf-8")
    for section in ("[tool_reviewer]", "[tool_reviewer_high_risk]",
                    "[tool_reviewer_contract]", "[tool_reviewer_tools]"):
        assert section in template, section
    assert "你是 NEOBOT tool reviewer" in template

    legacy: list[str] = []
    fallback: list[str] = []
    for path in (root / "app" / "src").rglob("*.py"):
        if "__pycache__" in path.parts:
            continue
        text = path.read_text(encoding="utf-8")
        if "security reviewer" in text:
            legacy.append(path.name)
        if "你是 NEOBOT tool reviewer" in text:
            fallback.append(path.name)

    assert legacy == []
    assert fallback == ["review.py"]
