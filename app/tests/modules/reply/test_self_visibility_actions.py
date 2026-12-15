"""外发盲区（自见性）回归：每个真实外发点都必须留下「通过什么发到了哪里、发了什么」。

覆盖 `docs/04-功能文档/缓存与外发盲区审计.md` §B.2 的盲区清单：

- `onebot__call` 的发送类动作（含合并转发/上传群文件/戳一戳）；
- 技能直发：`image_send`、沙箱 `send_file` / `send_chat_file`、表情包直发；
- 动作类：`poke_user`、`official_group_manage`、`react_emoji`（归属是「我做的」）；
- `group_management` / `friend_management`；
- 命令图片（`commands/service.py`）与凭据提示（`credential.py`）。

以及任务 1/2 的两条契约：

- self-sent 记录的 `call_id` == 本轮 Agno 的真实 tool_call id；
- 发送/外发类工具自己写了 full 记录时，工具执行层不再补 compact 条目
  （不再依赖 `_SEND_TOOLS` 工具名白名单）。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from neobot_contracts.models import ConversationRef, IncomingMessage
from neobot_contracts.ports.history import SentRecord
from neobot_contracts.ports.logging import NullLogger

from neobot_app.bot_accounts import bind_bot_accounts
from neobot_app.config.schemas.bot import Bot, BotConfig
from neobot_app.message.history_recorder import (
    SentAction,
    SentHistoryRecorder,
    record_sent_action,
    sent_action_scope,
)
from neobot_app.message.numbering import MessageNumbering
from neobot_app.message.queue import MessageQueue, QueueEntryType, SelfSentToolCall
from neobot_app.prompt.role_messages import build_role_messages
from neobot_app.reply.event import ReplyEvent, ReplyState
from neobot_app.reply.orchestrator import ReplyOrchestrator
from neobot_app.reply.sender import ReplySender

GROUP_KEY = "42"
GROUP_ID = "888"
BOT_QQ = 10001


# ── 假件 ────────────────────────────────────────────────────────────


class FakeAdapter:
    def __init__(self, *, response: Any = None, api_result: Any = None) -> None:
        self.calls: list[tuple[Any, list[dict]]] = []
        self.api_calls: list[tuple[str, dict]] = []
        self._response = response if response is not None else {"status": "ok", "retcode": 0}
        self._api_result = api_result if api_result is not None else {"status": "ok", "retcode": 0}

    async def send(self, conv_ref, segments, wait_response=True, **kwargs):
        self.calls.append((conv_ref, segments))
        return self._response

    async def call_api(self, action: str, params: dict):
        self.api_calls.append((action, dict(params)))
        return self._api_result


class FakeFileServer:
    _enabled = False

    def register_file(self, path) -> str:
        return f"file:///{Path(path).as_posix()}"


class FakeUow:
    def __init__(self) -> None:
        self.saved: list[IncomingMessage] = []
        self.messages = SimpleNamespace(save_message=self._save)
        self.commit = AsyncMock()

    async def _save(self, message: IncomingMessage) -> None:
        self.saved.append(message)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False


class FakeUowFactory:
    def __init__(self) -> None:
        self.uows: list[FakeUow] = []

    def __call__(self) -> FakeUow:
        uow = FakeUow()
        self.uows.append(uow)
        return uow


@pytest.fixture(autouse=True)
def _reset_bot_accounts():
    bind_bot_accounts(None, None)
    yield
    bind_bot_accounts(None, None)


def _config() -> BotConfig:
    config = BotConfig()
    config.bot = Bot(account=BOT_QQ)
    return config


def _recorder(queue: MessageQueue, *, friend_queue: MessageQueue | None = None) -> SentHistoryRecorder:
    return SentHistoryRecorder(
        config=_config(),
        group_queue=queue,
        friend_queue=(
            friend_queue if friend_queue is not None else MessageQueue(bot_account=BOT_QQ)
        ),
        bot_name="Bot",
        logger=NullLogger(),
    )


def _rebuilt(queue: MessageQueue, key: str = GROUP_KEY) -> list[dict]:
    return build_role_messages(queue, key, bot_account=BOT_QQ)


def _calls(messages: list[dict]) -> list[tuple[str, str, dict]]:
    return [
        (
            message["tool_calls"][0]["id"],
            message["tool_calls"][0]["function"]["name"],
            json.loads(message["tool_calls"][0]["function"]["arguments"]),
        )
        for message in messages
        if message.get("tool_calls")
    ]


def _tool_results(messages: list[dict]) -> list[dict]:
    return [json.loads(message["content"]) for message in messages if message.get("role") == "tool"]


def _orchestrator(*, adapter=None, uow_factory=None) -> ReplyOrchestrator:
    orch = ReplyOrchestrator.__new__(ReplyOrchestrator)
    orch._adapter = adapter or FakeAdapter()
    orch._file_server = FakeFileServer()
    orch._config = _config()
    orch._logger = NullLogger()
    orch._sender = ReplySender(
        adapter=orch._adapter,
        file_server=orch._file_server,
        config=orch._config,
        bot_name="Bot",
        self_sent_uow_factory=uow_factory,
        logger=NullLogger(),
    )
    orch._last_reply_time = {}
    orch._post_reply_hooks = []
    orch._group_queue = MessageQueue(bot_account=BOT_QQ)
    orch._friend_queue = MessageQueue(bot_account=BOT_QQ)
    orch._clear_unsent_marker = lambda event: None
    orch._record_reply_delivered = lambda *args, **kwargs: None
    orch._get_io_timeout_seconds = lambda: 5.0
    orch._get_max_wait_seconds = lambda: 1
    orch._get_model_response_timeout_seconds = lambda event: 5.0
    orch._get_dependency_timeout_seconds = lambda: 0.5
    orch._tool_failure_key = lambda name, args: f"{name}:{sorted(args)}"
    orch._tool_repeat_failure_hint = lambda name, failures: ""
    orch._provider = SimpleNamespace(native_vision=False)
    orch._record_debug = lambda *args, **kwargs: None

    async def _call_api(action: str, params: dict):
        return await orch._adapter.call_api(action, params)

    async def _send_with_timeout(conv_ref, segments, **kwargs):
        return await orch._adapter.send(conv_ref, segments)

    orch._call_api_with_timeout = _call_api
    orch._send_with_timeout = _send_with_timeout

    async def _emit(stage, event, **payload):
        return SimpleNamespace(consumed=False, payload={}, result=None)

    orch._emit_runtime_event = _emit
    return orch


def _event() -> ReplyEvent:
    event = ReplyEvent(
        mode="agent",
        conversation_ref=ConversationRef(kind="group", id=GROUP_KEY),
        bot_account=BOT_QQ,
    )
    event.transition(ReplyState.BUILDING_PROMPT)
    event.transition(ReplyState.GENERATING)
    return event


def _message_entries(queue: MessageQueue, key: str = GROUP_KEY) -> list:
    return [entry for entry in queue.entries(key) if entry.kind == QueueEntryType.MESSAGE]


# ── 1) call_id 贯通：self-sent 记录必须带真实 tool_call id ────────────


async def test_send_reply_self_sent_record_carries_real_call_id() -> None:
    """send_reply 的 self-sent 记录带本轮真实 call_id + 「通过什么发的」注记。"""
    queue = MessageQueue(bot_account=BOT_QQ)
    orch = _orchestrator()
    uow_factory = FakeUowFactory()
    orch._sender._self_sent_uow_factory = uow_factory

    await orch._agent_send_reply_handler(
        SimpleNamespace(reply_sent=False),
        _event(),
        queue,
        queue,
        GROUP_KEY,
        MessageNumbering(),
        "今晚九点集合",
        tool_call_id="call_real_1",
    )
    await asyncio.gather(*list(orch._sender._self_sent_persist_tasks), return_exceptions=True)

    entry = _message_entries(queue)[0]
    assert entry.tool_call.call_id == "call_real_1"

    messages = _rebuilt(queue)
    calls, results = _calls(messages), _tool_results(messages)
    assert calls[0][0] == "call_real_1"
    assert calls[0][1] == "send_reply"
    assert calls[0][2] == {"text": "今晚九点集合"}
    assert "你通过 send_reply（群 42）发送了：今晚九点集合" in results[0]["sent"]
    # 落盘的那份也带同一个 call_id（软重启后重建一致）
    assert uow_factory.uows[0].saved[0].tool_call["call_id"] == "call_real_1"


async def test_tool_exec_scope_supplies_call_id_to_action_records() -> None:
    """工具调用上下文里的外发记录自动带上真实 call_id（无需参数透传）。"""
    queue = MessageQueue(bot_account=BOT_QQ)
    recorder = _recorder(queue)

    with sent_action_scope(recorder=recorder, call_id="call_scope_9") as scope:
        assert record_sent_action(
            SentAction(
                tool="onebot__call",
                conversation=ConversationRef(kind="group", id=GROUP_KEY),
                action="send_group_msg",
                target="群 42",
                text="今晚九点集合",
            )
        )
        assert scope.recorded == 1

    entry = _message_entries(queue)[0]
    assert entry.tool_call.call_id == "call_scope_9"


# ── 2) 统一记录替代工具名白名单 ───────────────────────────────────────


class _SkillLikeExecutor:
    """模拟「自己记录外发」的技能类工具（image_send / onebot__call 等）。"""

    def __init__(self, calls: list[tuple[str, dict]]) -> None:
        self.calls = calls

    def is_tool_authorized(self, name: str) -> bool:
        return True

    def authorization_error(self, name: str) -> str:
        return f"工具 {name} 未授权"

    def set_current_tool_call_id(self, call_id: str) -> None:
        self.calls.append(("__set_call_id__", {"call_id": call_id}))

    async def execute(self, name: str, args: dict):
        # 工具内部真的发出去并自己写了记录（盲区路径的新写法）
        record_sent_action(
            SentAction(
                tool=name,
                conversation=ConversationRef(kind="group", id=GROUP_KEY),
                action="send_image",
                target="群 42",
                text="[图片:/tmp/a.png]",
                arguments={"group_id": GROUP_KEY},
            )
        )
        return json.dumps({"ok": True, "sent": "你通过 image_send__send_image（群 42）发送了：[图片:/tmp/a.png]"}, ensure_ascii=False)


async def test_tool_exec_skips_compact_record_when_tool_recorded_itself() -> None:
    queue = MessageQueue(bot_account=BOT_QQ)
    queue_copy = queue.clone(GROUP_KEY)
    orch = _orchestrator()
    executed: list[tuple[str, dict]] = []

    await orch.execute_reply_tool(
        "image_send__send_image",
        {"file_path": "/tmp/a.png", "group_id": GROUP_KEY},
        event=_event(),
        queue=queue,
        queue_copy=queue_copy,
        queue_key=GROUP_KEY,
        iteration=0,
        tool_call_id="call_img_1",
        reply_toolset=SimpleNamespace(executor=_SkillLikeExecutor(executed)),
        tool_name_by_call_id={},
        tool_failure_streak={},
        silent_remaining=lambda: None,
        reset_silent_deadline=lambda extra: None,
    )

    # call_id 先交给工具执行器，再由上下文写进记录
    assert executed[0] == ("__set_call_id__", {"call_id": "call_img_1"})
    # 工具自己写过 full 记录 → 不再补 compact 条目（也不再靠工具名白名单）
    assert [entry.kind for entry in queue.entries(GROUP_KEY) if entry.kind == QueueEntryType.TOOL_CALL] == []
    assert len(_message_entries(queue)) == 1
    messages = _rebuilt(queue)
    calls, results = _calls(messages), _tool_results(messages)
    assert calls[0][0] == "call_img_1"
    assert calls[0][1] == "image_send__send_image"
    assert "你通过 image_send__send_image（群 42）发送了：[图片:/tmp/a.png]" in results[0]["sent"]


# ── 3) onebot__call 发送类动作 ────────────────────────────────────────


async def test_onebot_call_send_group_msg_is_recorded_with_content(monkeypatch) -> None:
    """盲区 1：onebot__call(send_group_msg) 成功后历史里有正文与目标。"""
    import neobot_app.skills.onebot_skill as onebot_skill
    from neobot_app.skills.onebot_skill import OneBotSkill

    async def _approve(*args, **kwargs):
        return True, "ok", ""

    monkeypatch.setattr(onebot_skill, "review_action", _approve)

    queue = MessageQueue(bot_account=BOT_QQ)
    adapter = FakeAdapter(api_result={"status": "ok", "retcode": 0, "data": {"message_id": 777}})
    skill = OneBotSkill(
        adapter=adapter,
        docs={"actions": {}, "catalog": "test"},
        reviewer=object(),
        outbound=_recorder(queue),
    )

    payload = json.loads(
        await skill.execute(
            "call",
            {
                "action": "send_group_msg",
                "params": {"group_id": "42", "message": "今晚九点集合"},
                "pipeline_key": f"group:{GROUP_KEY}",
            },
        )
    )

    assert payload["ok"] is True
    assert "你通过 onebot__call·send_group_msg（群 42）发送了：今晚九点集合" == payload["sent"]
    assert adapter.api_calls == [("send_group_msg", {"group_id": "42", "message": "今晚九点集合"})]

    messages = _rebuilt(queue)
    calls, results = _calls(messages), _tool_results(messages)
    assert calls[0][1] == "onebot__call"
    assert calls[0][2]["action"] == "send_group_msg"
    assert calls[0][2]["params"]["message"] == "今晚九点集合"
    assert "今晚九点集合" in results[0]["sent"]


async def test_onebot_call_read_only_action_is_not_recorded() -> None:
    """只读动作（get_*）不该污染历史：不是外发行为。"""
    from neobot_app.skills.onebot_skill import OneBotSkill

    queue = MessageQueue(bot_account=BOT_QQ)
    skill = OneBotSkill(
        adapter=FakeAdapter(api_result={"status": "ok", "retcode": 0}),
        docs={"actions": {}, "catalog": "test"},
        outbound=_recorder(queue),
    )

    payload = json.loads(await skill.execute("call", {"action": "get_group_list", "params": {}}))

    assert payload["ok"] is True
    assert "sent" not in payload
    assert _message_entries(queue) == []


# ── 4) 技能直发：image_send / 沙箱发文件 / 表情包 ─────────────────────


async def test_image_send_records_image_index(tmp_path) -> None:
    from neobot_app.skills.image_send import ImageSendSkill

    image = tmp_path / "pic.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
    queue = MessageQueue(bot_account=BOT_QQ)
    skill = ImageSendSkill(
        adapter=FakeAdapter(),
        file_server=FakeFileServer(),
        outbound=_recorder(queue),
    )

    payload = json.loads(
        await skill.execute("send_image", {"file_path": str(image), "group_id": GROUP_ID})
    )

    assert payload["ok"] is True
    assert "你通过 image_send__send_image（群 888）发送了" in payload["sent"]

    messages = _rebuilt(queue, GROUP_ID)
    calls, results = _calls(messages), _tool_results(messages)
    assert calls[0][1] == "image_send__send_image"
    assert str(image) in results[0]["sent"]
    assert results[0]["artifacts"] == [str(image)]


async def test_sandbox_send_chat_file_records_file(tmp_path) -> None:
    from neobot_app.skills.sandbox_manager_skill import SandboxManagerSkill

    target = tmp_path / "report.pdf"
    target.write_bytes(b"%PDF-1.4")
    queue = MessageQueue(bot_account=BOT_QQ)
    skill = SandboxManagerSkill(
        adapter=FakeAdapter(),
        file_server=FakeFileServer(),
        outbound=_recorder(queue),
    )

    payload = json.loads(
        await skill.execute(
            "send_chat_file", {"path": str(target), "group_id": GROUP_ID}
        )
    )

    assert payload["ok"] is True
    assert "你通过 sandbox_manager__send_chat_file（群 888）发送了" in payload["sent"]
    messages = _rebuilt(queue, GROUP_ID)
    calls, results = _calls(messages), _tool_results(messages)
    assert calls[0][1] == "sandbox_manager__send_chat_file"
    assert results[0]["artifacts"] == [str(target)]


async def test_sticker_send_records_emoji(tmp_path) -> None:
    """盲区 2：表情包直发同样写回历史（同一张图不会被连发多次）。"""
    from neobot_app.emoji.service_parts.sending import _SendingMixin

    image = tmp_path / "a.png"
    image.write_bytes(b"png")
    queue = MessageQueue(bot_account=BOT_QQ)

    class _FakeEmojiService(_SendingMixin):
        def __init__(self) -> None:
            self._adapter = FakeAdapter()
            self._file_server = FakeFileServer()

        def get_entry(self, number: int):
            return SimpleNamespace(file_path=image, file_name="a.png")

        async def record_usage(self, number: int) -> None:
            return None

    service = _FakeEmojiService()
    recorder = _recorder(queue)
    with sent_action_scope(recorder=recorder, call_id="call_sticker"):
        await service.send_sticker(7, group_id=GROUP_ID)

    entry = _message_entries(queue, GROUP_ID)[0]
    assert entry.tool_call.name == "sticker__send_sticker"
    assert entry.tool_call.call_id == "call_sticker"
    results = _tool_results(_rebuilt(queue, GROUP_ID))
    assert "你通过 sticker__send_sticker（群 888）发送了：[表情包 #7 a.png]" == results[0]["sent"]


# ── 5) 动作类：poke_user / official_group_manage / react_emoji ────────


async def test_poke_user_records_who_was_poked() -> None:
    queue = MessageQueue(bot_account=BOT_QQ)
    orch = _orchestrator()
    recorder = _recorder(queue)

    with sent_action_scope(recorder=recorder, call_id="call_poke"):
        await orch._agent_poke_user_handler("group", GROUP_KEY, 987654, tool_call_id="call_poke")

    entry = _message_entries(queue)[0]
    assert entry.tool_call.name == "poke_user"
    assert entry.tool_call.arguments["action"] == "group_poke"
    results = _tool_results(_rebuilt(queue))
    assert "戳了戳 QQ 987654" in results[0]["sent"]
    assert "群 42" in results[0]["sent"]


async def test_failed_poke_is_not_recorded() -> None:
    """动作失败不能写「已戳过」：防谎报（沿用现有契约）。"""
    queue = MessageQueue(bot_account=BOT_QQ)
    orch = _orchestrator(adapter=FakeAdapter(api_result={"status": "failed", "retcode": 100}))
    orch._api_succeeded = lambda result: False

    with sent_action_scope(recorder=_recorder(queue), call_id="call_poke"):
        await orch._agent_poke_user_handler("group", GROUP_KEY, 987654)

    assert _message_entries(queue) == []


async def test_official_group_manage_records_action_and_target() -> None:
    queue = MessageQueue(bot_account=BOT_QQ)
    orch = _orchestrator(adapter=FakeAdapter(api_result={"status": "ok"}))
    orch._api_succeeded = lambda result: True

    with sent_action_scope(
        recorder=_recorder(queue),
        call_id="call_ban",
        conversation=ConversationRef(kind="group", id=GROUP_KEY),
    ):
        await orch._agent_official_group_manage_handler(
            action="ban",
            params={"group_id": "8000001", "user_id": "9000002", "duration_seconds": 600},
            tool_call_id="call_ban",
        )

    entry = _message_entries(queue)[0]
    assert entry.tool_call.name == "official_group_manage"
    assert entry.tool_call.call_id == "call_ban"
    results = _tool_results(_rebuilt(queue))
    assert "ban" in results[0]["sent"]
    assert "群 8000001" in results[0]["sent"] and "用户 9000002" in results[0]["sent"]


async def test_react_emoji_is_recorded_as_own_action_not_user_block(monkeypatch) -> None:
    """react_emoji 归属必须是「我做了」，不能渲染成 user 块（「有人回应了」）。"""
    import neobot_adapter.request.message as request_message

    async def _fake_like(**kwargs):
        return {"status": "ok"}

    monkeypatch.setattr(request_message, "set_msg_emoji_like", _fake_like)

    queue = MessageQueue(bot_account=BOT_QQ)
    queue_copy = queue.clone(GROUP_KEY)
    orch = _orchestrator()

    await orch._agent_react_emoji_handler(
        queue,
        queue_copy,
        GROUP_KEY,
        SimpleNamespace(get_message_id=lambda number: 1001),
        3,
        76,
        tool_call_id="call_react",
    )

    assert [entry for entry in queue.entries(GROUP_KEY) if entry.kind == QueueEntryType.REACTION] == []
    messages = _rebuilt(queue)
    user_blocks = [message["content"] for message in messages if message.get("role") == "user"]
    assert not [text for text in user_blocks if "表情回应" in text]
    calls, results = _calls(messages), _tool_results(messages)
    assert calls[0][1] == "react_emoji"
    assert calls[0][0] == "call_react"
    assert "做出表情回应" in results[0]["sent"]


# ── 6) group_management / friend_management ───────────────────────────


async def test_group_management_kick_is_recorded() -> None:
    from neobot_app.skills.group_management import GroupManagementSkill

    queue = MessageQueue(bot_account=BOT_QQ)
    skill = GroupManagementSkill(
        adapter=FakeAdapter(),
        credential_manager=SimpleNamespace(
            consume=lambda **kwargs: object()
        ),
        auto_review=False,
        config=_config(),
        outbound=_recorder(queue),
    )

    payload = json.loads(
        await skill.execute(
            "manage_group",
            {"action": "kick", "group_id": GROUP_KEY, "user_id": "987654"},
        )
    )

    assert payload["ok"] is True
    assert "你通过 group_management__manage_group·kick" in payload["sent"]
    calls = _calls(_rebuilt(queue))
    assert calls[0][1] == "group_management__manage_group"
    assert "用户 987654" in _tool_results(_rebuilt(queue))[0]["sent"]


async def test_friend_management_send_like_is_recorded() -> None:
    from neobot_app.skills.friend_management import FriendManagementSkill

    group_queue = MessageQueue(bot_account=BOT_QQ)
    friend_queue = MessageQueue(bot_account=BOT_QQ)
    skill = FriendManagementSkill(
        adapter=FakeAdapter(),
        outbound=_recorder(group_queue, friend_queue=friend_queue),
    )

    payload = json.loads(
        await skill.execute("manage_friend", {"action": "send_like", "user_id": "987654"})
    )

    assert payload["ok"] is True
    assert "friend_management__manage_friend" in payload["sent"]
    results = _tool_results(_rebuilt(friend_queue, "987654"))
    assert "用户 987654" in results[0]["sent"]


# ── 7) 命令图片与凭据提示 ─────────────────────────────────────────────


async def test_command_image_send_is_recorded(tmp_path) -> None:
    from neobot_app.commands.service import CommandService

    class _SpyHistory:
        def __init__(self) -> None:
            self.records: list[SentRecord] = []

        def record(self, record) -> None:
            self.records.append(record)

    history = _SpyHistory()
    service = CommandService(
        config=SimpleNamespace(
            chat=SimpleNamespace(admin_accounts=[1], sub_admin_accounts=[]),
            bot=SimpleNamespace(account=BOT_QQ, nick_name="Bot"),
        ),
        adapter=FakeAdapter(),
        file_server=FakeFileServer(),
        register_builtins=False,
        sent_history=history,
    )
    image = tmp_path / "help.png"
    image.write_bytes(b"png")

    assert await service._send_image_path("group", GROUP_ID, image, at_user_id=None) is True

    assert len(history.records) == 1
    record = history.records[0]
    assert record.kind == "command"
    assert record.text.startswith("[图片:")
    assert str(image) in record.text
    assert record.conversation == ConversationRef(kind="group", id=GROUP_ID)


async def test_credential_notice_is_recorded() -> None:
    from neobot_app.runtime.pipeline_parts.credential import _PipelineCredentialMixin

    group_queue = MessageQueue(bot_account=BOT_QQ)

    class _Pipeline(_PipelineCredentialMixin):
        def __init__(self) -> None:
            self.adapter = FakeAdapter()
            self._group_queue = group_queue
            self._friend_queue = MessageQueue(bot_account=BOT_QQ)
            self._config = _config()
            self._logger = NullLogger()

    from neobot_adapter.model.message import GroupMessage, MessageSegment

    message = GroupMessage(
        message_id=1,
        user_id=1,
        group_id=int(GROUP_KEY),
        message=[MessageSegment(type="text", data={"text": "/x"})],
        raw_message="/x",
    )
    pipeline = _Pipeline()

    await pipeline._send_credential_notice(
        message, group_queue, GROUP_KEY, "请让超级管理员发送凭据文本 ABC-123"
    )

    entry = _message_entries(group_queue)[0]
    assert entry.tool_call.name == "credential_notice"
    results = _tool_results(_rebuilt(group_queue))
    assert "ABC-123" in results[0]["sent"]


# ── 8) 记录器不应把失败/无队列当成异常 ────────────────────────────────


def test_record_sent_action_without_recorder_is_noop() -> None:
    """没有任何记录器时静默放弃：写历史失败绝不能反噬发送路径。"""
    assert record_sent_action(SentAction(tool="x", conversation=ConversationRef(kind="group", id="1"))) is False


def test_sent_history_recorder_record_action_pushes_and_persists() -> None:
    queue = MessageQueue(bot_account=BOT_QQ)
    recorder = _recorder(queue)

    assert record_sent_action(
        SentAction(
            conversation=ConversationRef(kind="group", id=GROUP_KEY),
            tool="onebot__call",
            action="send_private_msg",
            target="用户 5",
            text="私聊内容",
        ),
        recorder=recorder,
    )

    entry = _message_entries(queue)[0]
    assert entry.tool_call.compact is False
    assert entry.message.raw_message == "私聊内容"
    results = _tool_results(_rebuilt(queue))
    assert results[0]["sent"] == "你通过 onebot__call·send_private_msg（用户 5）发送了：私聊内容"


def test_self_sent_tool_call_payload_is_json_safe() -> None:
    """参数/回执必须是可落库的纯 dict（storage 只存不透明 JSON）。"""
    queue = MessageQueue(bot_account=BOT_QQ)
    recorder = _recorder(queue)
    record_sent_action(
        SentAction(
            conversation=ConversationRef(kind="group", id=GROUP_KEY),
            tool="onebot__call",
            action="send_group_msg",
            target="群 42",
            text="正文",
            arguments={"action": "send_group_msg", "params": {"message": "正文"}},
            artifacts=("tmp_abc",),
        ),
        recorder=recorder,
    )
    record = _message_entries(queue)[0].tool_call
    assert isinstance(record, SelfSentToolCall)
    json.dumps(record.arguments, ensure_ascii=False)
    json.dumps(record.result, ensure_ascii=False)
