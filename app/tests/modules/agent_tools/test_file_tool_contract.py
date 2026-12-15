"""Runtime gate, output budget plumbing and error-hint contract for file tools.

这些用例走真实的 `AgentToolRuntime.execute` 通道：文件工具的自限必须让结果一定
过得了 runtime 的输出闸门，模型看到的错误文案必须带上可执行的 hint。
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from neobot_app.agent_tools import runtime as runtime_module
from neobot_app.agent_tools.contracts import AgentToolError, ToolContext
from neobot_app.agent_tools.runtime import AgentToolRuntime
from neobot_app.config.schemas.bot import AgentToolsConfig


@pytest.fixture
async def runtime(tmp_path, make_sandbox, monkeypatch):
    # 输出预算已收为代码常量；用 monkeypatch 保留 8 KiB 闸门的边界测试。
    monkeypatch.setattr(runtime_module, "DEFAULT_MAX_OUTPUT_BYTES", 8192)
    instance = AgentToolRuntime(
        make_sandbox(),
        state_dir=tmp_path / "contract-state",
        config=AgentToolsConfig(mode="native"),
        provider=SimpleNamespace(),
        vision_provider=SimpleNamespace(),
    )
    yield instance
    await instance.close()


@pytest.fixture
def context():
    return ToolContext("group:123:main", "group:123", user_id=7, human_request=True)


def directory(runtime: AgentToolRuntime, context: ToolContext):
    return runtime.sandbox.ensure_temp_dir(context.chat_flow_id)


def test_runtime_passes_its_output_budget_to_the_file_tools(runtime):
    assert runtime.files.max_output_bytes == runtime_module.DEFAULT_MAX_OUTPUT_BYTES == 8192


async def test_read_page_fits_the_runtime_output_gate(runtime, context):
    """64 KB / 2000 行 tab+CRLF 文件：在 8 KiB 闸门下也必须能读到（不再是 OUTPUT_LIMIT）。"""
    payload = ("\t" * 8 + "x" * 22 + "\r\n") * 2000
    (directory(runtime, context) / "big.txt").write_bytes(payload.encode("utf-8"))

    args, pages = {"file_path": "big.txt"}, []
    while True:
        result = await runtime.execute("read", args, context)
        assert len(json.dumps(result, ensure_ascii=False).encode("utf-8")) <= runtime_module.DEFAULT_MAX_OUTPUT_BYTES
        assert "lines" not in result
        pages.append(result["content"])
        if result["next_offset"] is None:
            break
        args.update(offset=result["next_offset"], column=result["next_column"])

    assert "".join(pages) == payload.replace("\r\n", "\n")
    assert result["complete_observation"] is True


async def test_edit_accepts_several_edits_through_schema_validation(runtime, context):
    workspace = directory(runtime, context)
    (workspace / "notes.md").write_text("alpha\nbeta\ngamma\n", encoding="utf-8")
    await runtime.execute("read", {"file_path": "notes.md"}, context)

    result = await runtime.execute("edit", {"file_path": "notes.md", "edits": [
        {"old_string": "alpha", "new_string": "ALPHA"},
        {"old_string": "gamma", "new_string": "GAMMA"}]}, context)

    assert result["ok"] and result["replacements"] == 2, result
    assert (workspace / "notes.md").read_text(encoding="utf-8") == "ALPHA\nbeta\nGAMMA\n"
    with pytest.raises(AgentToolError) as rejected:
        await runtime.execute("edit", {"file_path": "notes.md", "edits": [
            {"old_string": "beta", "new_string": "B", "unknown": True}]}, context)
    assert rejected.value.code == "INVALID_ARGS"


async def test_not_utf8_error_carries_an_actionable_hint(runtime, context):
    (directory(runtime, context) / "latin.txt").write_bytes("caf\u00e9\n".encode("cp1252"))

    for name, extra in (("read", {}), ("edit", {"old_string": "caf", "new_string": "caf2"})):
        with pytest.raises(AgentToolError) as failure:
            await runtime.execute(name, {"file_path": "latin.txt", **extra}, context)
        assert failure.value.code == "not_utf8"
        # AgentToolError 只带 message：hint 必须并进文案，否则模型看不到下一步。
        assert "Do not read this file again" in str(failure.value)
