"""确定性风险路由：只把高风险调用送审，低风险直接放行。

覆盖三类高风险（sandbox_escape / host_exec / destructive_delete）+ 强制审查 +
低风险白名单 + 未知路径失败关闭。
"""

from __future__ import annotations

import pytest

from neobot_app.agent_tools.risk_router import (
    assess_risk,
    extract_paths,
    is_high_risk,
    looks_like_path,
)

ROOTS = ("/safe/sandbox", "/safe/workspace")


# ── 低风险：允许目录内读写 / 列目录 / 搜索 → 不审查 ──────────────────────────


@pytest.mark.parametrize(
    "action,tool,params",
    [
        ("agent_shared_write", "write", {"file_path": "shared:docs/a.md", "content": "hi"}),
        ("agent_shared_write", "edit_file", {"path": "notes.txt", "old_string": "a"}),
        ("read_file", "read", {"file_path": "notes.txt"}),
        ("list_files", "list_files", {"path": "."}),
        ("glob_files", "glob_files", {"pattern": "**/*.md"}),
        ("send_message", "send_reply", {"text": "在的"}),
        ("agent_shared_write", "write", {"file_path": "/safe/sandbox/temp/group:1/a.txt"}),
    ],
)
def test_low_risk_calls_are_not_sent_to_review(action, tool, params) -> None:
    assessment = assess_risk(action, tool, params, allowed_roots=ROOTS)

    assert assessment.high_risk is False, assessment.reasons
    assert is_high_risk(action, tool, params, allowed_roots=ROOTS) is False


# ── sandbox_escape ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "path",
    [
        "/etc/passwd",
        "../../outside.txt",
        "sub/../../escape.txt",
        "~/.ssh/id_rsa",
        "C:\\Windows\\System32\\config\\SAM",
        "\\\\server\\share\\secret.txt",
        "/safe/other/file.txt",
        "/safe/sandbox/../../etc/hosts",
    ],
)
def test_escaping_paths_are_sandbox_escape(path) -> None:
    assessment = assess_risk(
        "agent_shared_write", "write", {"file_path": path}, allowed_roots=ROOTS
    )

    assert assessment.high_risk is True
    assert "sandbox_escape" in assessment.categories


def test_sensitive_locations_without_allowed_roots() -> None:
    """没有沙箱策略时，敏感位置/越界特征仍然命中（失败关闭到审查）。"""
    for path in ("/etc/hosts", "~/.ssh/id_rsa", "../secrets.txt", "D:\\data\\x"):
        assert is_high_risk("read_file", "read", {"file_path": path}) is True, path


def test_path_inside_allowed_root_needs_no_review() -> None:
    assessment = assess_risk(
        "agent_shared_write", "write", {"file_path": "/safe/workspace/report.md"},
        allowed_roots=ROOTS,
    )

    assert assessment.high_risk is False


def test_unparseable_path_param_is_high_risk() -> None:
    """路径参数不是字符串（无法解析）→ 倾向高风险而不是猜着放行。"""
    assessment = assess_risk("agent_shared_write", "write", {"file_path": 12345})

    assert assessment.high_risk is True
    assert assessment.category == "sandbox_escape"


# ── host_exec ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("tool", ["run_python", "execute_command", "bash", "pwsh",
                                  "terminal_open", "terminal_send"])
def test_host_execution_tools_are_high_risk(tool) -> None:
    assessment = assess_risk("agent_execute", tool, {"code": "print(1)"})

    assert assessment.high_risk is True
    assert "host_exec" in assessment.categories


def test_agent_execute_action_is_host_exec() -> None:
    assessment = assess_risk("agent_execute", "write_file_base64", {"path": "binary"})

    assert assessment.high_risk is True
    assert assessment.category == "host_exec"


# ── destructive_delete ───────────────────────────────────────────────────────


@pytest.mark.parametrize("tool,action", [
    ("delete_file", "agent_shared_write"),
    ("remove_dir", "agent_shared_write"),
    ("unlink", "tool"),
    ("rmdir", "tool"),
    ("manage_group", "delete_msg"),
])
def test_delete_like_tool_or_action_names_are_high_risk(tool, action) -> None:
    assessment = assess_risk(action, tool, {"path": "notes.txt"})

    assert assessment.high_risk is True
    assert "destructive_delete" in assessment.categories


@pytest.mark.parametrize(
    "command",
    [
        "rm -rf /home/user/project",
        "rm -fr build",
        "rm -r ~/Documents",
        "rmdir /s /q C:\\important",
        "del /s /q *.*",
        "del /f /q *.log",
        "Remove-Item -Recurse -Force .\\build",
        "python -c \"import shutil; shutil.rmtree('/data')\"",
        "find . -name '*.tmp' -delete",
        "os.remove('important.db')",
        "git clean -fd",
    ],
)
def test_destructive_commands_in_params_are_high_risk(command) -> None:
    assessment = assess_risk("agent_execute", "run_python", {"code": command})

    assert assessment.high_risk is True
    assert "destructive_delete" in assessment.categories


# ── 强制审查 ─────────────────────────────────────────────────────────────────


def test_force_flag_always_reviews() -> None:
    assessment = assess_risk("send_reply", "send_reply", {"text": "你好"}, force=True)

    assert assessment.high_risk is True
    assert "调用方要求强制审查" in " ".join(assessment.reasons)


@pytest.mark.parametrize("safety", ["yellow", "red"])
def test_yellow_or_red_safety_is_high_risk(safety) -> None:
    """OneBot yellow/red（超管审核类动作）继续送审。"""
    assessment = assess_risk("send_poke", "onebot__call", {"user_id": 1}, safety=safety)

    assert assessment.high_risk is True


def test_green_safety_stays_low_risk() -> None:
    assessment = assess_risk("get_group_list", "onebot__call", {}, safety="green")

    assert assessment.high_risk is False


@pytest.mark.parametrize("action", ["agent_goal", "agent_plan", "agent_ralph"])
def test_explicit_authorization_gates_stay_under_review(action) -> None:
    """runtime 的 goal/plan/ralph 是显式人工授权门控，不走规则放行。"""
    assessment = assess_risk(action, "create_goal", {"objective": "做点事"})

    assert assessment.high_risk is True


# ── 证据与辅助 ───────────────────────────────────────────────────────────────


def test_evidence_is_empty_for_low_risk() -> None:
    assert assess_risk("read_file", "read", {"file_path": "a.txt"}).evidence() == {}


def test_assessment_carries_paths_and_reasons() -> None:
    assessment = assess_risk("agent_shared_write", "write", {"file_path": "../escape"})

    assert any("父级穿越" in reason for reason in assessment.reasons)
    assert "escape" in " ".join(assessment.paths)


def test_extract_paths_only_returns_path_like_values() -> None:
    paths = extract_paths(
        {"file_path": "shared:docs/a.md", "content": "普通文本", "nested": {"path": "../x"}}
    )

    assert "docs/a.md" in paths
    assert "../x" in paths
    assert "普通文本" not in paths


def test_looks_like_path() -> None:
    assert looks_like_path("/etc/passwd")
    assert looks_like_path("C:\\temp\\a.txt")
    assert looks_like_path("../a")
    assert not looks_like_path("notes.txt")
