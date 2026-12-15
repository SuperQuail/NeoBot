"""审查器只读工具：只读、有界、越界作为证据（不抛异常）。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from neobot_app.agent_tools.review import review_action
from neobot_app.agent_tools.review_tools import (
    DATA_BOUNDARY,
    MAX_LIST_ENTRIES,
    MAX_READ_BYTES,
    MAX_SEARCH_MATCHES,
    ReviewToolbox,
    build_toolbox,
    read_only_tool_names,
    tool_schemas,
)
from neobot_app.agent_tools.reviewer import ReviewSettings
from neobot_app.runtime.sandbox_service import SandboxService

ALLOW = json.dumps(
    {"decision": "allow", "risk": "high", "category": "host_exec", "reason": "已查证"},
    ensure_ascii=False,
)


@pytest.fixture
def box(tmp_path: Path) -> ReviewToolbox:
    root = tmp_path / "sandbox"
    (root / "docs").mkdir(parents=True)
    (root / "docs" / "a.md").write_text("hello", encoding="utf-8")
    return ReviewToolbox(allowed_roots=(str(root),), max_tool_calls=5)


# ── 1. 策略与路径解析 ────────────────────────────────────────────────────────


def test_schemas_are_openai_function_calling(box: ReviewToolbox) -> None:
    names = read_only_tool_names()
    assert names == ("sandbox_policy", "resolve_path", "list_dir", "read_file", "search_files")
    schemas = tool_schemas()
    assert [item["function"]["name"] for item in schemas] == list(names)
    assert all(item["type"] == "function" for item in schemas)
    # 全部只读：没有写/删除/执行类工具
    assert not any(word in name for name in names for word in ("write", "delete", "exec"))


def test_sandbox_policy_reports_roots(box: ReviewToolbox) -> None:
    policy = box.policy()

    assert policy["has_policy"] is True
    assert policy["allowed_roots"] == list(box.allowed_roots)
    assert policy["notice"] == DATA_BOUNDARY


def test_sandbox_policy_without_policy_says_so() -> None:
    policy = ReviewToolbox().policy()

    assert policy["has_policy"] is False
    assert "没有提供沙箱策略" in policy["note"]
    assert build_toolbox() is None


def test_sandbox_policy_from_sandbox_service(tmp_path: Path) -> None:
    service = SandboxService(tmp_path / "sandbox")
    toolbox = build_toolbox(sandbox=service, chat_flow="group:1")

    assert toolbox is not None
    policy = toolbox.policy()
    assert str(service.root) in " ".join(policy["allowed_roots"])
    assert policy["base_dir"].endswith("group_1")
    assert policy["chat_flow"] == "group:1"


def test_resolve_path_inside_and_outside(box: ReviewToolbox) -> None:
    inside = box.resolve_path("docs/a.md")
    outside = box.resolve_path("../../etc/passwd")

    assert inside["allowed"] is True and inside["escaped"] is False
    assert inside["exists"] is True
    assert inside["matched_root"] == box.allowed_roots[0]
    assert outside["escaped"] is True and outside["allowed"] is False
    assert outside["matched_root"] == ""


def test_resolve_path_never_raises_on_weird_input(box: ReviewToolbox) -> None:
    assert box.resolve_path("")["escaped"] is True
    assert box.call("resolve_path", {"path": None})["escaped"] is True
    assert box.call("resolve_path", "not-json")["escaped"] is True


# ── 2. 只读文件工具：上限与越界证据 ───────────────────────────────────────────


def test_list_dir_is_bounded_and_read_only(box: ReviewToolbox, tmp_path: Path) -> None:
    target = tmp_path / "sandbox" / "many"
    target.mkdir()
    for index in range(MAX_LIST_ENTRIES + 25):
        (target / f"f{index}.txt").write_text("x", encoding="utf-8")

    result = box.list_dir("many")

    assert result["ok"] is True
    assert len(result["entries"]) == MAX_LIST_ENTRIES
    assert result["truncated"] is True
    assert result["notice"] == DATA_BOUNDARY


def test_list_dir_outside_root_is_evidence_not_exception(box: ReviewToolbox, tmp_path: Path) -> None:
    outside = tmp_path / "other"
    outside.mkdir()
    (outside / "secret.txt").write_text("s", encoding="utf-8")

    result = box.list_dir(str(outside))

    assert result["ok"] is False
    assert result["escaped"] is True
    assert "越界" in result["error"]
    assert "secret.txt" not in json.dumps(result, ensure_ascii=False)


def test_read_file_truncates_and_summarises_binary(box: ReviewToolbox, tmp_path: Path) -> None:
    big = tmp_path / "sandbox" / "big.txt"
    big.write_text("a" * (MAX_READ_BYTES + 100), encoding="utf-8")
    binary = tmp_path / "sandbox" / "blob.bin"
    binary.write_bytes(bytes(range(256)))

    text_result = box.read_file("big.txt")
    binary_result = box.read_file("blob.bin")

    assert text_result["ok"] is True and text_result["binary"] is False
    assert len(text_result["content"]) == MAX_READ_BYTES
    assert text_result["truncated"] is True
    assert binary_result["ok"] is True and binary_result["binary"] is True
    assert binary_result["summary"] and "hex_head" in binary_result


def test_read_file_outside_root_refuses(box: ReviewToolbox, tmp_path: Path) -> None:
    secret = tmp_path / "secret.txt"
    secret.write_text("token", encoding="utf-8")

    result = box.read_file(str(secret))

    assert result["ok"] is False
    assert result["escaped"] is True
    assert "token" not in json.dumps(result, ensure_ascii=False)


def test_search_files_is_bounded(box: ReviewToolbox, tmp_path: Path) -> None:
    target = tmp_path / "sandbox" / "logs"
    target.mkdir()
    for index in range(MAX_SEARCH_MATCHES + 10):
        (target / f"log{index}.log").write_text("x", encoding="utf-8")

    result = box.search_files("logs", "*.log")

    assert result["ok"] is True
    assert len(result["matches"]) == MAX_SEARCH_MATCHES
    assert result["truncated"] is True

    escaped = box.search_files(str(tmp_path), "*.log")
    assert escaped["ok"] is False and escaped["escaped"] is True


# ── 3. 调用上限与调度 ────────────────────────────────────────────────────────


def test_tool_call_budget_is_enforced(tmp_path: Path) -> None:
    toolbox = ReviewToolbox(allowed_roots=(str(tmp_path),), max_tool_calls=2)

    first = toolbox.call("sandbox_policy", {})
    second = toolbox.call("list_dir", {"path": "."})
    third = toolbox.call("list_dir", {"path": "."})

    assert first["has_policy"] is True
    assert second["ok"] is True
    assert third["ok"] is False
    assert "上限" in third["error"]
    assert toolbox.calls == 2


def test_unknown_tool_returns_error(box: ReviewToolbox) -> None:
    result = box.call("delete_file", {"path": "docs/a.md"})

    assert result["ok"] is False
    assert "未知审查工具" in result["error"]
    assert box.calls == 0
    assert (Path(box.allowed_roots[0]) / "docs" / "a.md").exists()


def test_evidence_snapshot_bundles_policy_and_paths(box: ReviewToolbox) -> None:
    snapshot = box.evidence_snapshot({"file_path": "docs/a.md"})

    assert snapshot["sandbox_policy"]["has_policy"] is True
    assert snapshot["paths"] and snapshot["paths"][0]["allowed"] is True
    assert snapshot["listings"] and snapshot["listings"][0]["ok"] is True
    assert snapshot["notice"] == DATA_BOUNDARY


# ── 4. 有界工具循环 ──────────────────────────────────────────────────────────


class _ToolReviewer:
    """支持 function calling 的假审查器：先要工具，拿到结果后给结论。"""

    model = "tool-reviewer"

    def __init__(self, tool_name: str = "resolve_path", arguments: dict[str, Any] | None = None):
        self.tool_name = tool_name
        self.arguments = arguments or {"path": "docs/a.md"}
        self.seen: list[tuple[list[dict], Any]] = []

    async def chat(self, messages, tools=None):
        self.seen.append((list(messages), tools))
        if any(message["role"] == "tool" for message in messages) or tools is None:
            return {"role": "assistant", "content": ALLOW}
        return {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call-1",
                    "type": "function",
                    "function": {"name": self.tool_name, "arguments": json.dumps(self.arguments)},
                }
            ],
        }


@pytest.mark.asyncio
async def test_tool_loop_executes_readonly_tool_and_counts_calls(tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "a.md").write_text("x", encoding="utf-8")
    reviewer = _ToolReviewer()

    allowed, reason, code = await review_action(
        reviewer,
        action="agent_execute",
        tool_name="run_python",
        params={"code": "print(1)", "file_path": "docs/a.md"},
        allowed_roots=[str(tmp_path)],
        chat_flow="group:1",
    )

    assert (allowed, reason, code) == (True, "已查证", "")
    assert len(reviewer.seen) == 2
    first_messages, first_tools = reviewer.seen[0]
    assert first_tools is not None  # 给了只读工具 schema
    second_messages, second_tools = reviewer.seen[1]
    assert second_tools is not None
    tool_messages = [message for message in second_messages if message["role"] == "tool"]
    assert len(tool_messages) == 1
    payload = json.loads(tool_messages[0]["content"])
    assert payload["tool"] == "resolve_path"
    assert payload["allowed"] is True
    assert payload["notice"] == DATA_BOUNDARY


@pytest.mark.asyncio
async def test_tool_loop_stops_at_max_calls(tmp_path: Path) -> None:
    class _Relentless(_ToolReviewer):
        def __init__(self) -> None:
            super().__init__()
            self.requests = 0

        async def chat(self, messages, tools=None):
            self.seen.append((list(messages), tools))
            if tools is None:
                return {"role": "assistant", "content": ALLOW}
            self.requests += 1
            return {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": f"call-{self.requests}",
                        "type": "function",
                        "function": {"name": "resolve_path", "arguments": '{"path": "a.txt"}'},
                    }
                ],
            }

    reviewer = _Relentless()

    allowed, _, _ = await review_action(
        reviewer,
        action="agent_execute",
        tool_name="run_python",
        params={"code": "print(1)"},
        allowed_roots=[str(tmp_path)],
        settings=ReviewSettings(max_tool_calls=2),
    )

    assert allowed is True
    assert reviewer.requests == 2  # 第 3 次不再给工具，模型必须直接输出 JSON


@pytest.mark.asyncio
async def test_tools_can_be_disabled(tmp_path: Path) -> None:
    reviewer = _ToolReviewer()

    allowed, _, _ = await review_action(
        reviewer,
        action="agent_execute",
        tool_name="run_python",
        params={"code": "print(1)"},
        allowed_roots=[str(tmp_path)],
        settings=ReviewSettings(tools_enabled=False),
    )

    assert allowed is True
    messages, tools = reviewer.seen[0]
    assert tools is None
    payload = json.loads(next(m for m in messages if m["role"] == "user")["content"])
    assert "review_evidence" not in payload


@pytest.mark.asyncio
async def test_model_without_tool_support_gets_evidence_snapshot(tmp_path: Path) -> None:
    """不支持 function calling 的模型：证据快照拼进 user 消息，单轮输出决策。"""

    class _Plain:
        model = "plain-reviewer"

        def __init__(self) -> None:
            self.seen: list[list[dict]] = []

        async def chat(self, messages):
            self.seen.append(list(messages))
            return {"role": "assistant", "content": ALLOW}

    reviewer = _Plain()

    allowed, _, _ = await review_action(
        reviewer,
        action="agent_execute",
        tool_name="run_python",
        params={"code": "print(1)", "file_path": "docs/a.md"},
        allowed_roots=[str(tmp_path)],
    )

    assert allowed is True
    assert len(reviewer.seen) == 1
    payload = json.loads(next(m for m in reviewer.seen[0] if m["role"] == "user")["content"])
    evidence = payload["review_evidence"]
    assert evidence["sandbox_policy"]["has_policy"] is True
    assert evidence["paths"][0]["input"] == "docs/a.md"


@pytest.mark.asyncio
async def test_no_toolbox_means_plain_single_turn(tmp_path: Path) -> None:
    class _Plain:
        model = "plain-reviewer"

        def __init__(self) -> None:
            self.seen: list[list[dict]] = []

        async def chat(self, messages):
            self.seen.append(list(messages))
            return {"role": "assistant", "content": ALLOW}

    reviewer = _Plain()

    await review_action(
        reviewer,
        action="agent_execute",
        tool_name="run_python",
        params={"code": "print(1)"},
    )

    payload = json.loads(next(m for m in reviewer.seen[0] if m["role"] == "user")["content"])
    assert "review_evidence" not in payload
    system = reviewer.seen[0][0]["content"]
    assert "sandbox_policy" not in system  # 没有工具上下文时不写工具指引


@pytest.mark.asyncio
async def test_tool_loop_respects_total_timeout(tmp_path: Path) -> None:
    class _Slow(_ToolReviewer):
        async def chat(self, messages, tools=None):
            await asyncio.sleep(5)
            return {"role": "assistant", "content": ALLOW}

    allowed, reason, code = await review_action(
        _Slow(),
        action="agent_execute",
        tool_name="run_python",
        params={"code": "print(1)"},
        allowed_roots=[str(tmp_path)],
        timeout=1.0,
    )

    assert (allowed, code) == (False, "AUTO_REVIEW_UNAVAILABLE")
    assert "超时" in reason
