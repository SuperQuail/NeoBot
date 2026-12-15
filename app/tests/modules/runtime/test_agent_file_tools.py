"""Dedicated shared file-tool isolation, loss-prevention and budget regressions."""
from __future__ import annotations

import asyncio
import json
import os

import pytest

from neobot_app.runtime import agent_file_tools as module
from neobot_app.runtime.agent_file_tools import AgentFileTools
from neobot_app.runtime.sandbox_service import MAX_TEXT_READ_BYTES, SandboxService
from neobot_app.skills.sandbox_manager_skill import SandboxManagerSkill


@pytest.fixture
def env(tmp_path):
    service = SandboxService(tmp_path / "sandbox")
    directory = service.ensure_temp_dir("group:1")
    return service, AgentFileTools(service), directory


async def call(tools, name, args, owner="alice", flow="group:1"):
    return await tools.execute(name, args, owner=owner, chat_flow_id=flow)


async def test_edit_tail_over_64k_and_preserve_mixed_newlines(env):
    service, tools, directory = env
    original = ("你好 mixed\r\n" * 9000 + "TAIL old\rfinal\n").encode()
    path = directory / "large.txt"
    path.write_bytes(original)
    assert len(original) > MAX_TEXT_READ_BYTES
    read = await call(tools, "read", {"file_path": "large.txt"})
    assert read["ok"] and read["truncated"] and read["size"] == len(original)
    denied = await call(tools, "write", {"file_path": "large.txt", "content": read["content"]})
    assert denied["code"] == "incomplete_read"
    result = await call(tools, "edit", {"file_path": "large.txt", "old_string": "TAIL old", "new_string": "TAIL new"})
    assert result["ok"], result
    assert path.read_bytes() == original.replace(b"TAIL old", b"TAIL new")


async def test_legacy_edit_without_read_never_overwrites_preview(env):
    service, _, directory = env
    path = directory / "legacy.txt"
    original = b"header old\r\n" + b"x" * 100000 + b"tail old\r\n"
    path.write_bytes(original)
    skill = SandboxManagerSkill(service)
    result = json.loads(await skill.execute("edit_file", {"path": "legacy.txt", "chat_flow_id": "group:1",
                                                        "old_string": "tail old", "new_string": "tail new"}))
    assert result["ok"] and "compatibility_note" in result
    assert path.read_bytes() == original.replace(b"tail old", b"tail new")
    assert len(skill.get_tools()) == 14


async def test_utf8_long_line_pagination_and_complete_write(env):
    _, tools, directory = env
    original = "汉" * 40000 + "\r\n第二行\n结尾"
    path = directory / "utf8.txt"
    path.write_bytes(original.encode())
    args = {"file_path": "utf8.txt", "limit": 1}
    pages = []
    while True:
        result = await call(tools, "read", args)
        assert result["ok"], result
        assert len(result["content"].encode()) <= MAX_TEXT_READ_BYTES
        pages.append(result["content"])
        if result["next_offset"] is None:
            break
        args.update(offset=result["next_offset"], column=result["next_column"])
    # Display is LF-normalized: the model never sees the on-disk CR bytes, and
    # the result reports the original EOL instead.
    assert "".join(pages) == original.replace("\r\n", "\n")
    assert result["totalLines"] == 3 and result["complete_observation"]
    assert result["eol"] == "mixed" and result["eol_normalized"] is True
    empty = await call(tools, "write", {"file_path": "utf8.txt", "content": "", "expected_version": result["version"]})
    assert empty["ok"] and path.read_bytes() == b""
    read = await call(tools, "read", {"file_path": "utf8.txt"})
    assert read["content"] == "" and read["totalLines"] == 0
    # Single payload: lines[] and content must never both be shipped.
    assert "lines" not in read


async def test_new_empty_file_and_strict_argument_types(env):
    _, tools, directory = env
    assert (await call(tools, "write", {"file_path": "empty", "content": ""}))["ok"]
    assert (directory / "empty").read_bytes() == b""
    assert not (await call(tools, "write", {"file_path": "bad", "content": None}))["ok"]
    assert (await call(tools, "read", {"file_path": "empty", "offset": 0}))["code"] == "invalid_argument"
    assert (await call(tools, "read", {"file_path": "empty", "limit": True}))["code"] == "invalid_argument"


async def test_unique_replace_all_and_no_match(env):
    _, tools, directory = env
    path = directory / "edit"
    path.write_bytes(b"a\r\na\nb")
    assert (await call(tools, "edit", {"file_path": "edit", "old_string": "a", "new_string": "z"}))["code"] == "read_required"
    await call(tools, "read", {"file_path": "edit"})
    for old, code in [("a", "ambiguous_match"), ("missing", "no_match"), ("", "invalid_argument")]:
        result = await call(tools, "edit", {"file_path": "edit", "old_string": old, "new_string": ""})
        assert result["code"] == code
        assert path.read_bytes() == b"a\r\na\nb"
    result = await call(tools, "edit", {"file_path": "edit", "old_string": "a", "new_string": "", "replace_all": True})
    assert result["replacements"] == 2
    assert path.read_bytes() == b"\r\n\nb"


async def test_concurrent_same_owner_explicit_version_one_wins(env):
    service, tools, directory = env
    path = directory / "concurrent"
    path.write_bytes(b"a b")
    observed = await call(tools, "read", {"file_path": "concurrent"})
    # Two facades must share locks AND observations.
    other = AgentFileTools(service)
    results = await asyncio.gather(
        call(tools, "edit", {"file_path": "concurrent", "old_string": "a", "new_string": "A", "expected_version": observed["version"]}),
        call(other, "edit", {"file_path": "concurrent", "old_string": "b", "new_string": "B", "expected_version": observed["version"]}),
    )
    assert sum(r["ok"] for r in results) == 1, results
    assert [r["code"] for r in results if not r["ok"]] == ["stale_version"]


async def test_owner_observations_cannot_be_forged_and_external_staleness(env):
    _, tools, directory = env
    path = directory / "version"
    path.write_bytes(b"old")
    observed = await call(tools, "read", {"file_path": "version"})
    forged = await call(tools, "write", {"file_path": "version", "content": "evil", "expected_version": observed["version"]}, owner="bob")
    assert not forged["ok"] and path.read_bytes() == b"old"
    assert (await call(tools, "write", {"file_path": "version", "content": "evil"}, owner="bob"))["code"] == "read_required"
    path.write_bytes(b"external")
    stale = await call(tools, "write", {"file_path": "version", "content": "lost"})
    assert stale["code"] == "stale_version" and path.read_bytes() == b"external"


@pytest.mark.parametrize("operation", ["read", "write", "edit", "glob", "grep"])
async def test_no_parent_traversal_other_flow_absolute_or_argument_identity(env, operation):
    service, tools, directory = env
    other = service.ensure_temp_dir("group:2") / "secret.txt"
    other.write_text("secret", encoding="utf-8")
    base = {"content": "bad", "old_string": "secret", "new_string": "bad", "pattern": "*"}
    for value in ("../group_2/secret.txt", str(other), "../../docs/private"):
        result = await call(tools, operation, {**base, "path": value})
        assert result["code"] == "permission_denied", result
    result = await call(tools, operation, {**base, "path": "x", "owner": "victim"})
    assert result["code"] == "untrusted_context"
    result = await call(tools, operation, {**base, "path": "x"}, owner="")
    assert result["code"] == "permission_denied"
    assert other.read_text() == "secret"


async def test_explicit_shared_policy_and_readonly_resource(env, tmp_path):
    service, tools, _ = env
    assert (await call(tools, "write", {"file_path": "shared:docs/index.md", "content": "shared"}))["ok"]
    assert (await call(tools, "read", {"file_path": "shared:docs/index.md"}, owner="bob", flow="group:2"))["content"] == "shared"
    assert not (await call(tools, "write", {"file_path": "shared:temp/secret", "content": "bad"}))["ok"]
    assert AgentFileTools.is_shared_write("write", {"file_path": "shared:docs/a"})
    gallery = tmp_path / "gallery"
    gallery.mkdir()
    (gallery / "a.txt").write_text("readonly")
    readonly = AgentFileTools(SandboxService(service._root, allowed_read_dirs=[gallery]))
    assert (await call(readonly, "read", {"file_path": "shared:gallery/a.txt"}))["content"] == "readonly"
    assert (await call(readonly, "write", {"file_path": "shared:gallery/a.txt", "content": "bad"}))["code"] == "permission_denied"


async def test_glob_files_only_anchor_basename_and_truncation(env):
    _, tools, directory = env
    (directory / "nested").mkdir()
    for p in (directory / "a.txt", directory / "nested" / "b.txt", directory / ".hidden.txt"):
        p.write_text("match")
    result = await call(tools, "glob", {"pattern": "*.txt", "limit": 1})
    assert result["ok"] and len(result["paths"]) == 1 and result["truncated"]
    all_files = await call(tools, "glob", {"pattern": "**/*.txt"})
    assert len(all_files["paths"]) == 3 and not all_files["truncated"]
    anchored = await call(tools, "glob", {"pattern": "nested/*.txt"})
    # Result paths are relative to the flow directory, so they can be fed back
    # into read/write/edit without leaking host paths.
    assert anchored["paths"] == ["nested/b.txt"]
    assert not (await call(tools, "glob", {"pattern": "../*"}))["ok"]


async def test_search_truncation_invalid_regex_and_budget(env, monkeypatch):
    _, tools, directory = env
    (directory / "search.txt").write_text("match\n" * 10)
    result = await call(tools, "grep", {"pattern": "match", "include": "*.txt", "limit": 2})
    assert result["ok"] and len(result["matches"]) == 2 and result["truncated"]
    assert result["matches"][0]["lineNumber"] == 1
    assert not result["total_is_exact"]
    assert (await call(tools, "grep", {"pattern": "["}))["code"] == "invalid_pattern"
    monkeypatch.setattr(module, "MAX_SEARCH_BYTES", 5)
    limited = await call(tools, "grep", {"pattern": "match"})
    assert limited["truncated"] and "byte_limit" in limited["truncation_reasons"]


async def test_catastrophic_regex_is_killed_without_blocking_event_loop(env, monkeypatch):
    _, tools, directory = env
    (directory / "evil.txt").write_text("a" * 10000 + "!")
    monkeypatch.setattr(module, "REGEX_TIMEOUT_SECONDS", 0.3)
    task = asyncio.create_task(call(tools, "grep", {"pattern": "(a+)+$"}))
    await asyncio.sleep(0.05)
    assert not task.done()  # event loop ran while isolated regex worked
    result = await asyncio.wait_for(task, 3)
    assert result["code"] == "search_timeout"


async def test_atomic_failure_keeps_original_and_cleans_temporary(env, monkeypatch):
    service, tools, directory = env
    path = directory / "atomic"
    path.write_bytes(b"original")
    await call(tools, "read", {"file_path": "atomic"})
    def fail(*args):
        raise OSError("simulated replace failure")
    monkeypatch.setattr("neobot_app.runtime.sandbox_service.os.replace", fail)
    result = await call(tools, "write", {"file_path": "atomic", "content": "replacement"})
    assert not result["ok"] and path.read_bytes() == b"original"
    assert not list(directory.glob(".neobot-write-*"))
    assert not service._file_locks


async def test_legacy_partial_write_rejected_empty_write_accepted(env):
    service, _, directory = env
    path = directory / "legacy"
    path.write_bytes(b"x" * 100000)
    skill = SandboxManagerSkill(service)
    args = {"path": "legacy", "chat_flow_id": "group:1"}
    read = json.loads(await skill.execute("read_file", args))
    assert read["truncated"] and read["size"] == 100000
    write = json.loads(await skill.execute("write_file", {**args, "content": read["content"]}))
    assert write["code"] == "incomplete_read" and path.stat().st_size == 100000
    empty = json.loads(await skill.execute("write_file", {"path": "new-empty", "chat_flow_id": "group:1", "content": ""}))
    assert empty["ok"]


async def test_replacement_expansion_rejected_before_allocation(env, monkeypatch):
    _, tools, directory = env
    (directory / "expand").write_bytes(b"a" * 100)
    await call(tools, "read", {"file_path": "expand"})
    monkeypatch.setattr(module, "MAX_FILE_BYTES", 1000)
    result = await call(tools, "edit", {"file_path": "expand", "old_string": "a", "new_string": "b" * 100, "replace_all": True})
    assert result["code"] == "file_too_large"


async def test_sequential_mutations_advance_observation_but_partial_stays_partial(env):
    _, tools, directory = env
    result = await call(tools, "write", {"file_path": "sequence", "content": "one two"})
    assert result["ok"]
    edit = await call(tools, "edit", {"file_path": "sequence", "old_string": "one", "new_string": "ONE"})
    assert edit["ok"]
    again = await call(tools, "edit", {"file_path": "sequence", "old_string": "two", "new_string": "TWO"})
    assert again["ok"]
    assert (directory / "sequence").read_text() == "ONE TWO"
    (directory / "partial").write_bytes(b"x" * 100000 + b"tail")
    await call(tools, "read", {"file_path": "partial"})
    assert (await call(tools, "edit", {"file_path": "partial", "old_string": "tail", "new_string": "end"}))["ok"]
    overwrite = await call(tools, "write", {"file_path": "partial", "content": "x"})
    assert overwrite["code"] == "incomplete_read"


async def test_other_owner_concurrent_implicit_version_one_wins(env):
    _, tools, directory = env
    (directory / "race").write_bytes(b"a b")
    await call(tools, "read", {"file_path": "race"}, owner="alice")
    await call(tools, "read", {"file_path": "race"}, owner="bob")
    results = await asyncio.gather(
        call(tools, "edit", {"file_path": "race", "old_string": "a", "new_string": "A"}, owner="alice"),
        call(tools, "edit", {"file_path": "race", "old_string": "b", "new_string": "B"}, owner="bob"),
    )
    assert sum(r["ok"] for r in results) == 1
    assert [r["code"] for r in results if not r["ok"]] == ["stale_version"]


async def test_aliased_flow_identity_and_public_resolver(env):
    _, tools, directory = env
    (directory / "secret").write_bytes(b"secret")
    assert tools.resolve_path("secret", owner="alice", chat_flow_id="group:1") == directory / "secret"
    for flow in ("group_1", "group/1", "Group:1", "../group:1"):
        result = await call(tools, "read", {"file_path": "secret"}, flow=flow)
        assert result["code"] == "permission_denied", result


async def test_symlink_to_other_flow_denied(env):
    service, tools, directory = env
    other = service.ensure_temp_dir("group:2") / "secret"
    other.write_bytes(b"secret")
    try:
        (directory / "link").symlink_to(other)
    except OSError:
        pytest.skip("host does not grant symlink creation")
    for name in ("read", "write", "edit"):
        result = await call(tools, name, {"file_path": "link", "content": "bad", "old_string": "secret", "new_string": "bad"})
        assert result["code"] == "permission_denied"
    result = await call(tools, "glob", {"pattern": "*"})
    assert result["paths"] == [], result
    assert other.read_bytes() == b"secret"


async def test_recreate_removed_file_requires_confirming_absence(env):
    _, tools, directory = env
    assert (await call(tools, "write", {"file_path": "gone", "content": "old"}))["ok"]
    (directory / "gone").unlink()
    assert (await call(tools, "write", {"file_path": "gone", "content": "new"}))["code"] == "stale_version"
    assert (await call(tools, "read", {"file_path": "gone"}))["code"] == "not_found"
    assert (await call(tools, "write", {"file_path": "gone", "content": "new"}))["ok"]


def test_link_component_policy_without_host_symlink_privilege(env, monkeypatch):
    from pathlib import Path
    _, tools, directory = env
    blocked = directory / "linked"
    original = Path.is_symlink
    monkeypatch.setattr(Path, "is_symlink", lambda path: path == blocked or original(path))
    with pytest.raises(PermissionError, match="symlink"):
        tools.resolve_path("linked/file", owner="alice", chat_flow_id="group:1")


# ── 工作区排除（agent.sandbox.excluded_workspaces） ──────────────────


@pytest.fixture
def excluded_env(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "leak.txt").write_text("secret", encoding="utf-8")
    service = SandboxService(tmp_path / "sandbox", excluded_workspaces=[workspace])
    return AgentFileTools(service), workspace, outside


async def test_excluded_workspace_supports_read_write_edit_glob_grep(excluded_env):
    """Arrange 一个排除工作区，Act 用绝对路径做 write/read/edit/glob/grep，
    Assert 五个工具全部成功且命中工作区内的文件。"""
    tools, workspace, _ = excluded_env
    target = workspace / "notes.md"

    written = await call(tools, "write", {"file_path": str(target), "content": "alpha\nbeta\n"})
    assert written["ok"], written

    read = await call(tools, "read", {"file_path": str(target)})
    assert read["ok"] and "alpha" in read["content"], read

    edited = await call(
        tools, "edit",
        {"file_path": str(target), "old_string": "beta", "new_string": "gamma"},
    )
    assert edited["ok"], edited
    assert target.read_text(encoding="utf-8") == "alpha\ngamma\n"

    globbed = await call(tools, "glob", {"path": str(workspace), "pattern": "*.md"})
    assert globbed["ok"] and str(target) in globbed["paths"], globbed

    grepped = await call(
        tools, "grep",
        {"path": str(workspace), "pattern": "gamma", "include": "*.md"},
    )
    assert grepped["ok"] and grepped["matches"], grepped
    assert str(target) in {match["path"] for match in grepped["matches"]}


async def test_excluded_workspace_does_not_open_paths_outside_it(excluded_env):
    """Arrange 排除工作区之外的目录，Act 尝试读写其中的文件，
    Assert 仍然 permission_denied 且没有产生新文件。"""
    tools, _, outside = excluded_env

    denied_read = await call(tools, "read", {"file_path": str(outside / "leak.txt")})
    denied_write = await call(
        tools, "write", {"file_path": str(outside / "new.txt"), "content": "x"}
    )

    assert denied_read["code"] == "permission_denied", denied_read
    assert denied_write["code"] == "permission_denied", denied_write
    assert not (outside / "new.txt").exists()


async def test_excluded_workspace_keeps_traversal_and_shared_gate(excluded_env):
    """Arrange 一个含 .. 的绝对路径，Act 尝试写入，
    Assert 仍按父目录穿越拒绝，且普通路径不被识别成 shared 写（不触发凭据门控）。"""
    tools, workspace, _ = excluded_env

    traversal = await call(
        tools, "write",
        {"file_path": f"{workspace}/../escape.txt", "content": "x"},
    )

    assert traversal["code"] == "permission_denied", traversal
    assert tools.is_shared_write("write", {"file_path": str(workspace / "a.txt")}) is False


# ── 读取载荷与输出预算（P0-1） ────────────────────────────────────────


def _tab_crlf_lines(count: int = 2000) -> str:
    return ("\t" * 8 + "x" * 22 + "\r\n") * count


async def test_read_returns_one_payload_within_output_budget(env):
    """一个 64 KB / 2000 行的 tab 缩进 CRLF 文件：不再返回 lines[]+content 双份。"""
    _, tools, directory = env
    payload = _tab_crlf_lines()
    (directory / "big.txt").write_bytes(payload.encode("utf-8"))

    result = await call(tools, "read", {"file_path": "big.txt"})

    assert result["ok"], result
    assert "lines" not in result and "content" in result
    encoded = len(json.dumps(result, ensure_ascii=False).encode("utf-8"))
    assert encoded <= module.DEFAULT_MAX_OUTPUT_BYTES
    baseline = len("\n".join(f"{i + 1:6}\t{line.rstrip()}"
                            for i, line in enumerate(result["content"].split("\n"))).encode("utf-8"))
    assert encoded <= 1.5 * baseline
    assert result["content"] == payload.replace("\r\n", "\n")


async def test_read_pages_self_limit_under_a_small_output_budget(env):
    """小预算下每一页都必须过得了 runtime 的输出闸门，且分页仍能拼回全文。"""
    service, _, directory = env
    payload = _tab_crlf_lines()
    (directory / "big.txt").write_bytes(payload.encode("utf-8"))
    tools = AgentFileTools(service, max_output_bytes=4096)

    args, pages, guard = {"file_path": "big.txt"}, [], 0
    while True:
        guard += 1
        assert guard < 200, "pagination did not converge"
        result = await call(tools, "read", args)
        assert result["ok"], result
        assert len(json.dumps(result, ensure_ascii=False).encode("utf-8")) <= 4096
        pages.append(result["content"])
        if result["next_offset"] is None:
            break
        args.update(offset=result["next_offset"], column=result["next_column"])

    assert "".join(pages) == payload.replace("\r\n", "\n")
    assert result["complete_observation"] is True


async def test_undeliverable_read_page_never_registers_an_observation(env, monkeypatch):
    """读页交付不出去时不得登记观察，避免模型没看到内容却被标记为已读。"""
    service, _, directory = env
    path = directory / "huge.txt"
    path.write_bytes(b"x" * 5000)
    tools = AgentFileTools(service)
    monkeypatch.setattr(tools, "max_output_bytes", 100)

    result = await call(tools, "read", {"file_path": "huge.txt"})

    assert result["code"] == "output_limit", result
    assert tools._observation(("alice", "group:1", os.path.normcase(str(path)))) is None
    assert (await call(tools, "write", {"file_path": "huge.txt", "content": "x"}))["code"] == "read_required"


# ── 换行（EOL）语义（P0-2） ───────────────────────────────────────────


async def test_crlf_file_accepts_lf_old_string_and_stays_crlf(env):
    _, tools, directory = env
    path = directory / "crlf.py"
    path.write_bytes(b"def a():\r\n    return 1\r\n\r\ndef b():\r\n    return 2\r\n")
    read = await call(tools, "read", {"file_path": "crlf.py"})

    assert "\r" not in read["content"]
    assert read["eol"] == "crlf" and read["eol_normalized"] is True

    edit = await call(tools, "edit", {"file_path": "crlf.py",
                                      "old_string": "def a():\n    return 1\n",
                                      "new_string": "def a():\n    return 10\n"})

    assert edit["ok"], edit
    assert edit["eol"] == "crlf" and edit["eol_normalized"] is True
    assert path.read_bytes() == b"def a():\r\n    return 10\r\n\r\ndef b():\r\n    return 2\r\n"


async def test_write_keeps_the_existing_line_endings(env):
    _, tools, directory = env
    path = directory / "crlf.txt"
    path.write_bytes(b"old\r\nline\r\n")
    await call(tools, "read", {"file_path": "crlf.txt"})

    result = await call(tools, "write", {"file_path": "crlf.txt", "content": "one\ntwo\n"})

    assert result["ok"], result
    assert result["eol"] == "crlf" and result["eol_normalized"] is True
    assert path.read_bytes() == b"one\r\ntwo\r\n"


async def test_mixed_eol_file_stays_byte_exact_and_reports_mixed(env):
    _, tools, directory = env
    path = directory / "mixed.txt"
    path.write_bytes(b"one\r\ntwo\nthree\rfour\n")
    read = await call(tools, "read", {"file_path": "mixed.txt"})

    assert read["eol"] == "mixed" and read["eol_normalized"] is True and "eol_note" in read
    # 逐字节精确（CR 也参与匹配）时才命中，且不还原、不批量改写行尾。
    hit = await call(tools, "edit", {"file_path": "mixed.txt",
                                     "old_string": "one\r\ntwo", "new_string": "ONE\r\nTWO"})
    assert hit["ok"] and hit["eol"] == "mixed" and "eol_note" in hit, hit
    assert path.read_bytes() == b"ONE\r\nTWO\nthree\rfour\n"
    miss = await call(tools, "edit", {"file_path": "mixed.txt", "old_string": "three\nfour", "new_string": "x"})
    assert miss["code"] == "no_match" and "mixed" in miss["hint"], miss
    assert path.read_bytes() == b"ONE\r\nTWO\nthree\rfour\n"


# ── 非 UTF-8 / 二进制闭环（P0-3） ────────────────────────────────────


async def test_non_utf8_reports_actionable_not_utf8_for_read_edit_and_write(env):
    _, tools, directory = env
    path = directory / "latin.txt"
    path.write_bytes("caf\u00e9 na\u00efve\n".encode("cp1252"))

    for name, args in (("read", {}),
                       ("edit", {"old_string": "caf", "new_string": "caf2"}),
                       ("write", {"content": "x"})):
        result = await call(tools, name, {"file_path": "latin.txt", **args})
        assert result["code"] == "not_utf8", (name, result)
        assert "hint" in result and "read" in result["hint"].lower()

    assert path.read_bytes() == "caf\u00e9 na\u00efve\n".encode("cp1252")


async def test_binary_and_image_reads_return_metadata_only(env):
    _, tools, directory = env
    (directory / "blob.bin").write_bytes(b"\x00\x01\x02hello\x00")
    (directory / "pic.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)

    binary = await call(tools, "read", {"file_path": "blob.bin"})
    image = await call(tools, "read", {"file_path": "pic.png"})

    assert binary["ok"] and binary["type"] == "binary" and binary["size"] == 9
    assert "content" not in binary and binary["note"]
    assert image["ok"] and image["type"] == "image" and image["format"] == "PNG"
    assert "content" not in image
    # 非文本读取不构成"已读"，不能被后续整文件覆盖利用。
    assert (await call(tools, "write", {"file_path": "blob.bin", "content": "x"}))["code"] == "read_required"


# ── 编辑回执 / 诊断 / 多段（P1-1、P1-2、P1-4） ───────────────────────


async def test_edit_receipt_carries_numbered_diff_snippet(env):
    _, tools, directory = env
    path = directory / "receipt.py"
    path.write_bytes(b"one\ntwo\nthree\nfour\nfive\nsix\nseven\n")
    await call(tools, "read", {"file_path": "receipt.py"})

    edit = await call(tools, "edit", {"file_path": "receipt.py", "old_string": "four", "new_string": "FOUR"})

    assert edit["ok"], edit
    assert edit["changed_lines"] == [{"start": 4, "end": 4}]
    assert "+    4|FOUR" in edit["diff"]
    assert "     3|three" in edit["diff"]
    assert edit["match_mode"] == "exact" and edit["replacements"] == 1
    assert path.read_bytes() == b"one\ntwo\nthree\nFOUR\nfive\nsix\nseven\n"


async def test_large_replacement_diff_is_bounded(env):
    _, tools, directory = env
    path = directory / "big.txt"
    path.write_bytes("".join(f"line{index}\n" for index in range(400)).encode("utf-8"))
    await call(tools, "read", {"file_path": "big.txt"})
    old = "".join(f"line{index}\n" for index in range(250))
    new = "".join(f"LINE{index}\n" for index in range(250))

    edit = await call(tools, "edit", {"file_path": "big.txt", "old_string": old, "new_string": new})

    assert edit["ok"], edit
    assert edit["diff_truncated"] is True
    assert len(edit["diff"].split("\n")) <= module.DIFF_MAX_LINES
    assert path.read_text(encoding="utf-8").startswith("LINE0\n")


async def test_bulk_replace_all_applies_without_building_a_diff_map(env):
    _, tools, directory = env
    path = directory / "bulk.txt"
    path.write_bytes(b"x\n" * 3000)
    await call(tools, "read", {"file_path": "bulk.txt"})

    edit = await call(tools, "edit", {"file_path": "bulk.txt", "old_string": "x", "new_string": "y",
                                      "replace_all": True})

    assert edit["ok"] and edit["replacements"] == 3000, edit
    assert edit["diff_truncated"] is True and "diff" not in edit
    assert path.read_bytes() == b"y\n" * 3000
    # 小规模 replace_all 仍然给逐处 diff 片段。
    small = directory / "small.txt"
    small.write_bytes(b"x\nx\nx\n")
    await call(tools, "read", {"file_path": "small.txt"})
    receipt = await call(tools, "edit", {"file_path": "small.txt", "old_string": "x", "new_string": "y",
                                        "replace_all": True})
    assert receipt["replacements"] == 3 and receipt["changed_lines"] == [{"start": 1, "end": 3}]
    assert "+    1|y" in receipt["diff"]


async def test_no_match_names_candidate_lines_and_ambiguity_names_occurrences(env):
    _, tools, directory = env
    path = directory / "diag.py"
    path.write_bytes(b"def a():\n    return 1\n\ndef b():\n    return 2\n")
    await call(tools, "read", {"file_path": "diag.py"})

    miss = await call(tools, "edit", {"file_path": "diag.py",
                                      "old_string": "def b():\n    return 99\n", "new_string": "x"})

    assert miss["code"] == "no_match"
    assert '4: "def b():"' in miss["error"]
    assert "hint" in miss
    assert path.read_bytes() == b"def a():\n    return 1\n\ndef b():\n    return 2\n"

    (directory / "dup.py").write_bytes(b"x = 1\ny = 2\nx = 1\n")
    await call(tools, "read", {"file_path": "dup.py"})
    ambiguous = await call(tools, "edit", {"file_path": "dup.py", "old_string": "x = 1", "new_string": "x = 9"})
    assert ambiguous["code"] == "ambiguous_match"
    assert "lines 1, 3" in ambiguous["error"], ambiguous


async def test_whitespace_tolerance_matches_once_and_reports_mode(env):
    _, tools, directory = env
    path = directory / "indent.py"
    path.write_bytes(b"def a():\n    return 1\n\ndef b():\n    return 2\n")
    await call(tools, "read", {"file_path": "indent.py"})

    edit = await call(tools, "edit", {"file_path": "indent.py",
                                      "old_string": "def b():\n  return 2\n",
                                      "new_string": "def b():\n    return 22\n"})

    assert edit["ok"], edit
    assert edit["match_mode"] == "trim"
    assert path.read_bytes() == b"def a():\n    return 1\n\ndef b():\n    return 22\n"


async def test_tolerant_match_keeps_the_matched_lines_line_endings(env):
    """容错匹配只改内容，不顺手把命中行的行尾从 CRLF 改成 LF。"""
    _, tools, directory = env
    path = directory / "mixed_indent.txt"
    path.write_bytes(b"a\r\n  value\r\n  other\r\nb\n")
    await call(tools, "read", {"file_path": "mixed_indent.txt"})

    edit = await call(tools, "edit", {"file_path": "mixed_indent.txt",
                                      "old_string": "value\nother", "new_string": "VALUE\nOTHER"})

    assert edit["ok"] and edit["match_mode"] == "trim", edit
    # 命中末行的 CRLF 被保留（未被容器统一改写），其余字节原样不动。
    assert path.read_bytes() == b"a\r\nVALUE\nOTHER\r\nb\n"


async def test_tolerant_match_does_not_relax_uniqueness(env):
    _, tools, directory = env
    path = directory / "twice.py"
    path.write_bytes(b"  value\n  value\n  value\n")
    await call(tools, "read", {"file_path": "twice.py"})

    result = await call(tools, "edit", {"file_path": "twice.py", "old_string": "value\nvalue", "new_string": "x"})

    assert result["code"] == "ambiguous_match", result
    assert path.read_bytes() == b"  value\n  value\n  value\n"


async def test_multi_edit_applies_in_order_and_is_all_or_nothing(env):
    _, tools, directory = env
    path = directory / "multi.py"
    path.write_bytes(b"alpha\nbeta\ngamma\ndelta\n")
    await call(tools, "read", {"file_path": "multi.py"})

    edit = await call(tools, "edit", {"file_path": "multi.py", "edits": [
        {"old_string": "alpha", "new_string": "ALPHA"},
        {"old_string": "gamma", "new_string": "GAMMA"},
        {"old_string": "delta", "new_string": "DELTA"}]})

    assert edit["ok"] and edit["replacements"] == 3, edit
    assert edit["changed_lines"] == [{"start": 1, "end": 1}, {"start": 3, "end": 4}]
    assert path.read_bytes() == b"ALPHA\nbeta\nGAMMA\nDELTA\n"
    before = path.read_bytes()
    broken = await call(tools, "edit", {"file_path": "multi.py", "edits": [
        {"old_string": "beta", "new_string": "BETA"},
        {"old_string": "missing", "new_string": "x"}]})
    assert broken["code"] == "no_match"
    assert path.read_bytes() == before
    mixed = await call(tools, "edit", {"file_path": "multi.py", "old_string": "beta", "new_string": "B",
                                       "edits": [{"old_string": "beta", "new_string": "B"}]})
    assert mixed["code"] == "invalid_argument"


async def test_edit_rejects_identical_and_unknown_arguments(env):
    _, tools, directory = env
    path = directory / "same.py"
    path.write_bytes(b"value\n")
    await call(tools, "read", {"file_path": "same.py"})

    identical = await call(tools, "edit", {"file_path": "same.py", "old_string": "value", "new_string": "value"})
    assert identical["code"] == "invalid_argument", identical
    unknown = await call(tools, "edit", {"file_path": "same.py",
                                         "edits": [{"old_string": "value", "new_string": "v", "extra": 1}]})
    assert unknown["code"] == "invalid_argument"
    assert path.read_bytes() == b"value\n"


# ── 目录语义 / 越界偏移 / 结果路径（P2-1、P2-2、P2-4） ───────────────


async def test_directory_read_and_offset_past_eof_are_explicit(env):
    _, tools, directory = env
    (directory / "sub").mkdir()
    (directory / "lines.txt").write_bytes(b"a\nb\nc\n")

    directory_read = await call(tools, "read", {"file_path": "sub"})
    eof = await call(tools, "read", {"file_path": "lines.txt", "offset": 99})

    assert directory_read["code"] == "is_directory" and "glob" in directory_read["hint"]
    assert eof["code"] == "offset_beyond_eof" and "3 lines" in eof["error"]


async def test_result_paths_stay_relative_to_the_flow_directory(env):
    _, tools, directory = env
    (directory / "sub").mkdir()
    (directory / "sub" / "deep.txt").write_bytes(b"deep\n")

    read = await call(tools, "read", {"file_path": "sub/deep.txt"})
    globbed = await call(tools, "glob", {"pattern": "**/*.txt"})
    grepped = await call(tools, "grep", {"pattern": "deep", "include": "*.txt"})
    shared = await call(tools, "write", {"file_path": "shared:docs/note.md", "content": "shared"})

    assert read["path"] == "sub/deep.txt"
    assert globbed["paths"] == ["sub/deep.txt"] and globbed["root"] == "."
    assert grepped["matches"][0]["path"] == "sub/deep.txt" and grepped["root"] == "."
    # shared: 结果必须按 shared: 形式回填，绝对路径在 flow 解析里是被拒绝的。
    assert shared["path"] == "shared:docs/note.md"
    assert str(directory) not in json.dumps(globbed)


# ── 搜索忽略规则（P1-3） ─────────────────────────────────────────────


async def test_search_skips_dependency_dirs_and_root_gitignore(env):
    _, tools, directory = env
    (directory / "node_modules").mkdir()
    (directory / "node_modules" / "fake.js").write_text("var x;", encoding="utf-8")
    (directory / ".venv" / "lib").mkdir(parents=True)
    (directory / ".venv" / "lib" / "dep.py").write_text("x = 1", encoding="utf-8")
    (directory / "keep.py").write_text("keep = 1", encoding="utf-8")
    (directory / "drop.log").write_text("log", encoding="utf-8")
    (directory / "secret").mkdir()
    (directory / "secret" / "hidden.py").write_text("hidden = 1", encoding="utf-8")
    (directory / ".gitignore").write_text("*.log\nsecret/\n# comment\n", encoding="utf-8")

    python_files = await call(tools, "glob", {"pattern": "**/*.py"})
    logs = await call(tools, "glob", {"pattern": "**/*.log"})

    assert python_files["paths"] == ["keep.py"], python_files["paths"]
    assert logs["paths"] == []
    assert python_files["ok"] and python_files["truncation_reasons"] == []

