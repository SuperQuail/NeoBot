"""GroupManagementSkill — 群管理（管理员/禁言/踢人/群名/精华/撤回等）。"""

from __future__ import annotations

import json
from typing import Any

from neobot_app.skills.base import SkillModule
from neobot_app.agent_tools.review import (
    review_action,
    review_settings_from_config as _review_settings_from_config,
)

def _json(data: dict[str, Any]) -> str:
    return json.dumps(data, ensure_ascii=False, sort_keys=True)

class GroupManagementSkill(SkillModule):
    """群管理 Skill — 管理员、禁言、踢人、群名/备注、头衔、加群请求、精华、撤回。"""

    @property
    def name(self) -> str:
        return "group_management"

    @property
    def description(self) -> str:
        return "群管理：管理员设置、禁言、踢人、群名/备注/名片/头衔、加群请求、精华消息、撤回"

    @property
    def instructions(self) -> str:
        return (
            "群管理 Skill 提供以下能力（manage_group 工具）：\n\n"
            "  set_admin — 设置/取消管理员（需群主权限）\n"
            "  set_ban — 禁言用户（duration 秒）\n"
            "  set_whole_ban — 全员禁言\n"
            "  kick — 踢出群\n"
            "  set_card — 修改群名片\n"
            "  set_group_name / set_group_remark — 修改群名/备注\n"
            "  set_special_title — 设置头衔\n"
            "  handle_add_request — 处理加群请求\n"
            "  set_essence / delete_essence — 精华消息管理\n"
            "  delete_msg — 撤回消息"
        )

    def __init__(
        self,
        adapter: Any = None,
        credential_manager: Any = None,
        *,
        reviewer: Any = None,
        auto_review: bool = True,
        review_timeout_seconds: float = 30.0,
        review_settings: Any = None,
        config: Any = None,
        outbound: Any = None,
    ) -> None:
        self._adapter = adapter
        #: 外发记录器（统一记录入口的宿主）：群管理动作必须有历史留痕。
        self._outbound = outbound
        self._credential_manager = credential_manager
        self._reviewer = reviewer
        self._auto_review = bool(auto_review)
        self._review_timeout = max(1.0, float(review_timeout_seconds or 30.0))
        self._config = config
        self._review_settings = review_settings

    def reset(self) -> None:
        pass

    def get_tools(self) -> list[dict]:
        if self._adapter is None:
            return []
        return [
            self._tool_def(
                "manage_group",
                "群管理：管理员、禁言、踢人、退群、群名/群备注/群名片/头衔、加群请求、精华、撤回。"
                "踢人(kick)与退群(quit_group)需要超级管理员凭据,"
                "凭据不足时先调用 credential__request 申请(见凭据操作说明)。",
                {
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": [
                                "set_admin", "set_ban", "set_whole_ban", "kick",
                                "quit_group", "set_card", "set_group_name", "set_group_remark",
                                "set_special_title", "handle_add_request",
                                "set_essence", "delete_essence", "delete_msg",
                            ],
                            "description": "要执行的群管理动作。",
                        },
                        "group_id": {"type": ["string", "integer"], "description": "群 ID（OneBot 为群号，官方通道为 openid）"},
                        "user_id": {"type": ["string", "integer"], "description": "目标用户 ID（OneBot 为 QQ 号，官方通道为 openid）"},
                        "enable": {"type": "boolean", "description": "是否启用/设为管理员/全员禁言"},
                        "duration": {"type": "integer", "description": "禁言秒数"},
                        "reject_add_request": {"type": "boolean", "description": "踢人后是否拒绝再次加群"},
                        "text": {"type": "string", "description": "群名、备注、名片或头衔"},
                        "flag": {"type": "string", "description": "加群请求 flag"},
                        "approve": {"type": "boolean", "description": "是否同意请求"},
                        "reason": {"type": "string", "description": "拒绝理由"},
                        "message_id": {"type": "integer", "description": "消息 ID，用于撤回/精华"},
                    },
                    "required": ["action"],
                },
            ),
        ]

    async def execute(self, tool_name: str, args: dict[str, Any]) -> str:
        handler = _HANDLERS.get(tool_name)
        if handler is None:
            return _json({"ok": False, "error": f"unknown group_management tool: {tool_name}"})
        return await handler(self, args)

# ── Handlers ──

async def _handle_manage_group(self: GroupManagementSkill, args: dict) -> str:
    if self._adapter is None:
        return _json({"ok": False, "error": "adapter 未配置"})
    action = str(args.get("action", "")).strip()
    try:
        # 需要凭据的动作:执行前校验并消费凭据
        if action in _CREDENTIAL_ACTIONS:
            group_id = _as_id(args.get("group_id"))
            if group_id is None:
                return _json({"ok": False, "error": "缺少参数 group_id"})
            chat_flow = f"group:{group_id}"
            credential = None
            if self._credential_manager is not None:
                credential = self._credential_manager.consume(
                    chat_flow=chat_flow, action=action
                )
            if credential is None:
                if self._auto_review and self._reviewer is not None:
                    allowed, reason, code = await review_action(
                        self._reviewer,
                        action=action,
                        tool_name="manage_group",
                        params=args,
                        timeout=self._review_timeout,
                        domain="QQ group management",
                        # 群管理动作（踢人/禁言/撤回等）属于显式凭据门控：必须审查
                        force=True,
                        settings=(
                            self._review_settings
                            if self._review_settings is not None
                            else _review_settings_from_config(self._config)
                        ),
                        chat_flow=chat_flow,
                    )
                    if allowed:
                        credential = True
                    elif code != "AUTO_REVIEW_UNAVAILABLE":
                        return _json({
                            "ok": False,
                            "code": "AUTO_REVIEW_DENIED",
                            "error": (
                                f"操作 {action} 被自动审查拒绝：{reason}。"
                                "若认为审查器误判，可调用 credential__request 申请管理员凭据覆盖。"
                            ),
                            "request_tool": "credential__request",
                            "request_args": {"action": action, "credential_type": "one_time"},
                            "review_reason": reason,
                        })
                    else:
                        return _json({"ok": False, "code": "AUTO_REVIEW_UNAVAILABLE", "error": f"自动审查不可用（{reason}），请申请管理员凭据后重试。"})
                else:
                    return _json({
                        "ok": False,
                        "error": (
                            f"操作 {action} 需要超级管理员凭据。"
                            f"请先调用 credential__request 申请凭据(action=\"{action}\"),"
                            "再请超级管理员在群内发送凭据文本,然后重试本操作。"
                        ),
                    })
        api_action, params = _group_action_params(action, args)
        result = await self._adapter.call_api(api_action, params)
        payload = {"ok": True, "action": action, "api": api_action, "result": str(result)}
        if _api_ok(result):
            # 群管理有社会后果：下一轮必须知道自己已经做过，否则会重复操作
            # （第二次必然 retcode!=0，模型会当成「工具坏了」继续重试）。
            from neobot_app.skills.outbound import record_skill_send

            note = record_skill_send(
                tool="group_management__manage_group",
                action=action,
                args=args,
                text=_group_action_summary(action, params),
                target=_group_action_target(args),
                origin="skill:group_management",
                recorder=self._outbound,
            )
            if note:
                payload["sent"] = note
        return _json(payload)
    except Exception as e:
        return _json({"ok": False, "error": str(e)})

# 需要凭据的风险操作
_CREDENTIAL_ACTIONS = frozenset({"kick", "quit_group"})


def _api_ok(result: Any) -> bool:
    """OneBot 回执是否成功：dict 或带 status/retcode 的对象都支持。"""
    if result is None:
        return False
    if isinstance(result, dict):
        status = result.get("status")
        retcode = result.get("retcode")
    else:
        status = getattr(result, "status", None)
        retcode = getattr(result, "retcode", None)
    if status in (None, "ok", "async") and retcode in (None, 0):
        return True
    return False


def _group_action_target(args: dict) -> str:
    parts: list[str] = []
    group_id = args.get("group_id")
    user_id = args.get("user_id")
    message_id = args.get("message_id")
    if group_id not in (None, ""):
        parts.append(f"群 {group_id}")
    if user_id not in (None, ""):
        parts.append(f"用户 {user_id}")
    if message_id not in (None, ""):
        parts.append(f"消息 {message_id}")
    return " · ".join(parts)


def _group_action_summary(action: str, params: dict[str, Any]) -> str:
    """群管理动作的一句话描述（写回历史正文）。"""
    detail = " ".join(f"{key}={value}" for key, value in params.items() if key not in {"group_id", "user_id"})
    target = _group_action_target(params)
    return f"{action} {target} {detail}".strip()


def _group_action_params(action: str, args: dict) -> tuple[str, dict[str, Any]]:
    group_id = _as_id(args.get("group_id"))
    user_id = _as_id(args.get("user_id"))
    message_id = _as_int(args.get("message_id"))
    text = _as_str(args.get("text"))

    if action == "set_admin":
        return "set_group_admin", {
            "group_id": _require(group_id, "group_id"),
            "user_id": _require(user_id, "user_id"),
            "enable": bool(args.get("enable")),
        }
    if action == "set_ban":
        return "set_group_ban", {
            "group_id": _require(group_id, "group_id"),
            "user_id": _require(user_id, "user_id"),
            "duration": _require(_as_int(args.get("duration")), "duration"),
        }
    if action == "set_whole_ban":
        return "set_group_whole_ban", {
            "group_id": _require(group_id, "group_id"),
            "enable": bool(args.get("enable", True)),
        }
    if action == "kick":
        return "set_group_kick", {
            "group_id": _require(group_id, "group_id"),
            "user_id": _require(user_id, "user_id"),
            "reject_add_request": bool(args.get("reject_add_request", False)),
        }
    if action == "quit_group":
        return "set_group_leave", {
            "group_id": _require(group_id, "group_id"),
        }
    if action == "set_card":
        return "set_group_card", {
            "group_id": _require(group_id, "group_id"),
            "user_id": _require(user_id, "user_id"),
            "card": _require(text, "text"),
        }
    if action == "set_group_name":
        return "set_group_name", {
            "group_id": _require(group_id, "group_id"),
            "group_name": _require(text, "text"),
        }
    if action == "set_group_remark":
        return "set_group_remark", {
            "group_id": _require(group_id, "group_id"),
            "remark": _require(text, "text"),
        }
    if action == "set_special_title":
        return "set_group_special_title", {
            "group_id": _require(group_id, "group_id"),
            "user_id": _require(user_id, "user_id"),
            "special_title": _require(text, "text"),
        }
    if action == "handle_add_request":
        return "set_group_add_request", {
            "flag": _require(_as_str(args.get("flag")), "flag"),
            "approve": bool(args.get("approve", True)),
            "reason": _as_str(args.get("reason")) or "",
        }
    if action == "set_essence":
        return "set_essence_msg", {"message_id": _require(message_id, "message_id")}
    if action == "delete_essence":
        return "delete_essence_msg", {"message_id": _require(message_id, "message_id")}
    if action == "delete_msg":
        return "delete_msg", {"message_id": _require(message_id, "message_id")}
    raise ValueError(f"未知群管理动作: {action}")

def _as_id(value: Any) -> int | str | None:
    """群/用户本地 ID：纯数字保留 int（OneBot 协议原义），openid 原样透传。"""
    if value in (None, ""):
        return None
    text = str(value).strip()
    if not text:
        return None
    return int(text) if text.isdigit() else text


def _as_int(value: Any) -> int | None:
    if value in (None, ""):
        return None
    return int(value)

def _as_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None

def _require(value: Any, name: str) -> Any:
    if value is None or value == "":
        raise ValueError(f"缺少参数 {name}")
    return value

_HANDLERS = {
    "manage_group": _handle_manage_group,
}
