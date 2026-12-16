"""FavorabilitySkill — 好感度调整。"""

from __future__ import annotations

import json
from typing import Any

from neobot_app.skills.base import SkillModule

def _json(data: dict[str, Any]) -> str:
    return json.dumps(data, ensure_ascii=False, sort_keys=True)

class FavorabilitySkill(SkillModule):
    """好感度 Skill — 调整用户好感度。"""

    @property
    def name(self) -> str:
        return "favorability"

    @property
    def description(self) -> str:
        return "好感度管理：调整用户好感度，幅度有上限"

    @property
    def instructions(self) -> str:
        return (
            "好感度 Skill 提供以下能力：\n\n"
            "  search_favorability — 按昵称、QQ号或官方 openid 搜索用户并查看 bot 对其的好感度。\n"
            "  update_favorability — 调整用户好感度，每次变更幅度有限制。"
            "根据近期聊天中用户表现出的态度、行为、互动质量等综合判断，适当调整好感度。"
        )

    def __init__(
        self,
        profile_service: Any = None,
        max_change: int = 5,
        min_value: int = -1000,
        max_value: int = 1000,
    ) -> None:
        self._profile_service = profile_service
        self._max_change = max_change
        self._min_value = min_value
        self._max_value = max_value

    def reset(self) -> None:
        pass

    def get_tools(self) -> list[dict]:
        if self._profile_service is None:
            return []
        tools = [
            self._tool_def(
                "search_favorability",
                "按昵称、QQ号或官方 openid 搜索用户，并查看 bot 对该用户的好感度（数值与等级）。"
                "可精确传入 QQ号/openid，也可用昵称/备注模糊搜索。",
                {
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "昵称、QQ号或官方 openid",
                        },
                        "limit": {
                            "type": "integer",
                            "description": "可选，最多返回条数，默认 10，最大 50",
                        },
                    },
                    "required": ["query"],
                },
            ),
        ]
        if self._max_change > 0:
            tools.append(
                self._tool_def(
                    "update_favorability",
                    f"调整用户好感度。每次变更幅度限制在 ±{self._max_change} 以内，"
                    f"范围 {self._min_value} 到 {self._max_value}。"
                    "根据近期聊天中用户表现出的态度、行为、互动质量等综合判断，适当调整好感度。"
                    "正向互动增加好感度，负向互动减少好感度。",
                    {
                        "properties": {
                            "user_id": {"type": "string", "description": "目标QQ号或官方 openid"},
                            "change": {
                                "type": "integer",
                                "description": f"好感度变更量，范围 [{-self._max_change}, {self._max_change}]",
                            },
                            "reason": {"type": "string", "description": "可选，变更原因简述"},
                        },
                        "required": ["user_id", "change"],
                    },
                )
            )
        return tools

    async def execute(self, tool_name: str, args: dict[str, Any]) -> str:
        handler = _HANDLERS.get(tool_name)
        if handler is None:
            return _json({"ok": False, "error": f"unknown favorability tool: {tool_name}"})
        return await handler(self, args)

# ── Handlers ──

async def _handle_search_favorability(self: FavorabilitySkill, args: dict) -> str:
    if self._profile_service is None:
        return _json({"ok": False, "error": "profile_service 未配置"})
    query = str(args.get("query", "")).strip()
    if not query:
        return _json({"ok": False, "error": "缺少 query（昵称/QQ号/openid）"})
    search = getattr(self._profile_service, "search_users", None)
    if not callable(search):
        return _json({"ok": False, "error": "当前资料服务不支持搜索用户"})
    try:
        results = await search(query, limit=args.get("limit", 10))
        return _json({"ok": True, "query": query, "count": len(results), "results": results})
    except Exception as e:
        return _json({"ok": False, "error": str(e)})


async def _handle_update_favorability(self: FavorabilitySkill, args: dict) -> str:
    if self._profile_service is None:
        return _json({"ok": False, "error": "profile_service 未配置"})
    user_id = str(args.get("user_id", "")).strip()
    try:
        change = int(args.get("change", 0))
    except (TypeError, ValueError, OverflowError):
        return _json({"ok": False, "error": "change 必须为整数"})
    reason = str(args.get("reason", "")).strip()
    if not user_id or change == 0:
        return _json({"ok": False, "error": "缺少必要参数或变更量为0"})
    try:
        result = await self._profile_service.update_favorability(
            user_id, change, reason=reason,
            max_change=self._max_change, min_value=self._min_value, max_value=self._max_value,
        )
        return _json({"ok": True, "result": result})
    except Exception as e:
        return _json({"ok": False, "error": str(e)})

_HANDLERS = {
    "search_favorability": _handle_search_favorability,
    "update_favorability": _handle_update_favorability,
}
