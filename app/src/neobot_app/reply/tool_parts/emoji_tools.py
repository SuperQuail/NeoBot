"""表情包工具（由 reply/tools.py 拆分）。"""

from __future__ import annotations

import json

from neobot_chat.schema.types import ToolDefinition

from neobot_app.reply.tool_parts.common import _MAX_EMOJI_PAGE_SIZE, _tool_def


class _EmojiToolsMixin:
    async def _execute_inspect_emoji(self, args: dict) -> str:
        if self._emoji is None:
            return "错误：表情包服务未配置"
        number = args.get("emoji_number")
        if isinstance(number, bool) or not isinstance(number, (int, str)):
            return "错误：emoji_number 必须为正整数"
        try:
            number = int(number)
        except ValueError:
            return "错误：emoji_number 必须为正整数"
        entry = self._emoji.get_entry(number) if number > 0 else None
        if entry is None:
            return f"错误：表情包编号不存在：{number}"
        if getattr(self._native_vision_provider, "native_vision", False) is not True:
            return json.dumps(
                {
                    "ok": True,
                    "emoji_number": number,
                    "visual_review": False,
                    "description": entry.analysis_text or entry.file_name,
                    "message": "当前模型不支持视觉，图片未加载；请仅依据描述决定是否发送。",
                },
                ensure_ascii=False,
            )
        from neobot_app.skills.image_context_skill import ImageContextSkill

        return await ImageContextSkill(emoji_service=self._emoji).execute("add_image", {"emoji_id": number})

    def note_emoji_images_added(self, result: object) -> None:
        """Remember only successful emoji image payloads, never tool arguments."""
        parts = getattr(result, "image_parts", [])
        if not parts:
            return
        try:
            metadata = json.loads(str(result))
        except (ValueError, TypeError):
            return
        if metadata.get("ok") is not True:
            return
        for image, part in zip(metadata.get("images", []), parts):
            number = image.get("emoji_number")
            url = part.get("image_url", {}).get("url")
            if isinstance(number, int) and url:
                self._emoji_pending_review[number] = url

    def confirm_emoji_images_in_request(self, messages: list[dict]) -> None:
        """Require a later model request to contain the exact selected image."""
        urls = {
            part.get("image_url", {}).get("url")
            for message in messages
            if isinstance(message.get("content"), list)
            for part in message["content"]
            if isinstance(part, dict) and part.get("type") == "image_url"
        }
        for number, url in list(self._emoji_pending_review.items()):
            if url in urls:
                self._emoji_reviewed.add(number)
                del self._emoji_pending_review[number]

    def _execute_list_emojis(self, args: dict) -> str:
        """分页列出自定义表情包（文本形式，编号可直接用于发送工具）。"""
        if self._emoji is None:
            return "错误：表情包服务未配置"
        try:
            offset = max(0, int(args.get("offset") or 0))
        except (ValueError, TypeError):
            return "错误：offset 必须为整数"
        raw_limit = args.get("limit")
        limit: int | None = None
        if raw_limit is not None:
            try:
                limit = int(raw_limit)
            except (ValueError, TypeError):
                return "错误：limit 必须为整数"
            if limit <= 0:
                return "错误：limit 必须为正整数"
            limit = min(limit, _MAX_EMOJI_PAGE_SIZE)
        text = self._emoji.build_list_text(offset=offset, limit=limit)
        if not text:
            return "当前没有可用的自定义表情包"
        return text

    def _execute_search_custom_emoji(self, args: dict) -> str:
        if self._emoji is None:
            return "错误：表情包服务未配置"
        keyword = str(args.get("keyword") or "").strip()
        if not keyword:
            return "错误：keyword 不能为空"
        results = self._emoji.search_entries(keyword)
        if not results:
            return f'未找到与"{keyword}"相关的自定义表情包'
        lines = [f'搜索"{keyword}"的结果（按使用次数从少到多排列）：']
        for number, entry in results:
            usage_info = f" [已用{entry.use_count}次]" if entry.use_count > 0 else ""
            lines.append(
                f"  #{number}: {entry.analysis_text}{usage_info} ({entry.file_name})"
            )
        return "\n".join(lines)

    async def _execute_react_emoji(self, args: dict) -> str:
        if self._react_emoji is None:
            return "错误：react_emoji 处理器未配置"
        try:
            message_number = int(args.get("message_number", -1))
        except (ValueError, TypeError):
            return "错误：message_number 必须为整数"
        try:
            emoji_id = int(args.get("qq_emoji_id", args.get("emoji_id", -1)))
        except (ValueError, TypeError):
            return "错误：qq_emoji_id 必须为整数"
        if message_number <= 0:
            return f"错误：message_number 无效，收到 {message_number}"
        if emoji_id < 0:
            return f"错误：qq_emoji_id 无效，收到 {emoji_id}"
        return await self._react_emoji(message_number=message_number, emoji_id=emoji_id)

    def _execute_search_qq_emoji(self, args: dict) -> str:
        if self._search_emoji is None:
            return "错误：search_qq_emoji 处理器未配置"
        keyword = str(args.get("keyword") or "").strip()
        if not keyword:
            return "错误：keyword 不能为空"
        return self._search_emoji(keyword=keyword)

    def _define_emoji_tools(self, tools: list[ToolDefinition]) -> None:
        if self._emoji is not None:
            tools.append(
                _tool_def(
                    "inspect_emoji",
                    "按编号查看一张已选中的自定义表情包，不发送。先用候选文本、list_emojis 或 "
                    "search_custom_emoji 选择，再调用本工具；不要把全部候选图片加入上下文。"
                    "视觉模型必须在下一轮看到图片并确认适合当前语境后，才用 send_reply.emoji_numbers 发送。"
                    "非视觉模型只返回描述，明确说明未看图，可依据描述决定是否发送。",
                    {
                        "properties": {
                            "emoji_number": {"type": "integer", "minimum": 1, "description": "选中的表情包编号"},
                        },
                        "required": ["emoji_number"],
                    },
                ),
            )
            tools.append(
                _tool_def(
                    "list_emojis",
                    "分页查看自定义表情包库（非QQ表情），只返回编号与描述。"
                    "按描述选中后，视觉模型须先用 inspect_emoji 看图确认，再用 send_reply.emoji_numbers 发送。"
                    "列表按使用次数从少到多排列（使用次数均衡器），"
                    "因此优先选前面的编号。不确定用哪个表情包时先调用本工具；"
                    "已经有关键词时用 search_custom_emoji 更省 token。",
                    {
                        "properties": {
                            "offset": {
                                "type": "integer",
                                "description": "从第几个开始（0 起）。翻页时用上一次结果里的提示值。",
                            },
                            "limit": {
                                "type": "integer",
                                "description": "本次返回条数，默认取配置的表情包每页数量。",
                            },
                        },
                        "required": [],
                    },
                ),
            )
            tools.append(
                _tool_def(
                    "search_custom_emoji",
                    "按关键词搜索自定义表情包（非QQ表情）。在表情包描述和文件名中匹配关键词，"
                    "结果按使用次数从少到多排列。已有关键词时优先用本工具；"
                    "没有明确关键词、想看有哪些表情包时用 list_emojis。",
                    {
                        "properties": {
                            "keyword": {
                                "type": "string",
                                "description": '搜索关键词，如"狗"、"贴纸"、"猫"等。',
                            },
                        },
                        "required": ["keyword"],
                    },
                ),
            )
        if self._react_emoji is not None:
            tools.append(
                _tool_def(
                    "react_emoji",
                    "对指定消息做出QQ表情回应（emoji like）。调用前如果不确定表情ID，"
                    "可先用 search_qq_emoji 工具搜索表情关键词获取表情ID。",
                    {
                        "properties": {
                            "message_number": {
                                "type": "integer",
                                "description": "要回应的消息编号。",
                            },
                            "qq_emoji_id": {
                                "type": "integer",
                                "description": "QQ 表情的数字 ID，来自 search_qq_emoji。常用表情如：76(赞)、66(爱心)、46(猪头)、182(笑哭)、128(猪)。",
                            },
                        },
                        "required": ["message_number", "qq_emoji_id"],
                    },
                ),
            )
        if self._search_emoji is not None:
            tools.append(
                _tool_def(
                    "search_qq_emoji",
                    "搜索QQ内置表情。按关键词搜索表情名称，返回匹配的表情ID和名称列表。"
                    "找到合适的表情后，可使用 react_emoji 工具发送表情回应。",
                    {
                        "properties": {
                            "keyword": {
                                "type": "string",
                                "description": "搜索关键词，如「猪」、「赞」、「笑哭」等。",
                            },
                        },
                        "required": ["keyword"],
                    },
                ),
            )
