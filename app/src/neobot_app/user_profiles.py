"""用户资料刷新与提示词文本组装辅助工具。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import random
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any, Optional

from neobot_contracts.ports.logging import Logger, NullLogger

from neobot_app.utils.prompt_text import escape_prompt_text

from neobot_app.bot_accounts import identity_text
from neobot_app.user_identity import (
    canonical_group_id,
    canonical_user_id,
    display_user_id,
    group_number_for,
    profile_identity,
    qq_for_user,
)
from neobot_app.favorability import (
    FAVORABILITY_MAX,
    FAVORABILITY_MIN,
    clamp_favorability,
    favorability_to_text,
)
from neobot_app.time_context import now_utc, to_utc
from neobot_storage._retry import _is_locked_error


_FAVORABILITY_UPDATE_ATTEMPTS = 12
#: 参与「档案是否变化」指纹的用户资料字段（与提示词注入的资料保持一致）
_PROFILE_SIGNATURE_FIELDS = (
    "nick_name",
    "remark",
    "profile",
    "avatar_analysis",
    "sex",
    "known_gender",
    "birthday",
    "age",
    "city",
    "country",
    "labs",
    "relation_ship",
    "long_nick",
)


def _sex_to_text(value: object) -> str | None:
    raw = getattr(value, "value", value)
    if raw == "male":
        return "男"
    if raw == "female":
        return "女"
    return None


def _normalize_datetime(value: object) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    return to_utc(value)


class UserProfileService:
    """保持用户资料为最新状态，并将其渲染为可直接用于提示词的文本。"""

    def __init__(
        self,
        adapter: Any,
        uow_factory: Any,
        config: Any,
        logger: Logger | None = None,
        archive_memory_service: Any | None = None,
    ) -> None:
        self._adapter = adapter
        self._uow_factory = uow_factory
        self._config = config
        self._logger = logger or NullLogger()
        self._archive_memory_service = archive_memory_service

    @staticmethod
    def _user_key(user_id: Any) -> str:
        """资料/档案主键归一：已 link 的 QQ 号统一落到 openid。"""
        return canonical_user_id(identity_text(user_id))

    @staticmethod
    def _group_key(group_id: Any) -> str:
        return canonical_group_id(identity_text(group_id))

    def _get_dependency_timeout_seconds(self) -> float:
        return 10.0

    async def _adapter_call(self, awaitable: Any, *, action: str, **log_fields: Any) -> Any:
        try:
            return await asyncio.wait_for(
                awaitable,
                timeout=self._get_dependency_timeout_seconds(),
            )
        except asyncio.TimeoutError:
            self._logger.warning(
                "用户资料适配器调用超时",
                action=action,
                timeout_seconds=self._get_dependency_timeout_seconds(),
                **log_fields,
            )
            raise

    async def ensure_user_profile(
        self,
        user_id: str | int,
        *,
        observed_fields: Optional[dict[str, Any]] = None,
    ) -> Any | None:
        user_id_str = str(user_id)
        canonical = self._user_key(user_id_str)
        record = await self.get_user(canonical)
        if record is not None and observed_fields:
            record = await self._merge_observed_fields(canonical, record, observed_fields)

        if record is None or self._needs_refresh(record):
            record = await self._refresh_user_profile(
                user_id_str,
                canonical_id=canonical,
                observed_fields=observed_fields,
                current_profile=record,
            )
        return record

    async def get_user(self, user_id: str | int) -> Any | None:
        async with self._uow_factory() as uow:
            return await uow.profiles.get_user(self._user_key(user_id))

    async def get_group(self, group_id: str | int) -> Any | None:
        async with self._uow_factory() as uow:
            return await uow.profiles.get_group(self._group_key(group_id))

    async def search_users(
        self,
        query: str | int,
        *,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """按昵称/备注/QQ号/openid 搜索用户，并返回好感度摘要。"""
        text = str(query or "").strip()
        if not text:
            return []
        try:
            max_results = max(1, min(int(limit or 10), 50))
        except (TypeError, ValueError):
            max_results = 10

        records: list[Any] = []
        seen_ids: set[str] = set()
        async with self._uow_factory() as uow:
            repo = uow.profiles
            lookup_ids: list[str] = []
            canonical = self._user_key(text)
            for candidate in (canonical, text):
                if candidate and candidate not in lookup_ids:
                    lookup_ids.append(candidate)
            for uid in lookup_ids:
                record = await repo.get_user(uid)
                if record is not None:
                    records.append(record)
            search = getattr(repo, "search_users", None)
            if callable(search):
                rows = await search(text, limit=max_results * 2)
                records.extend(list(rows or []))

            results: list[dict[str, Any]] = []
            for record in records:
                raw_id = str(getattr(record, "user_id", "") or "").strip()
                if not raw_id:
                    continue
                key = self._user_key(raw_id) or raw_id
                if key in seen_ids:
                    continue
                seen_ids.add(key)
                if key != raw_id:
                    canonical_record = await repo.get_user(key)
                    if canonical_record is not None:
                        record = canonical_record
                favorability = int(getattr(record, "favorability", 0) or 0)
                results.append(
                    {
                        "user_id": key,
                        "identity": profile_identity(key),
                        "nick_name": getattr(record, "nick_name", None) or "",
                        "remark": getattr(record, "remark", None) or "",
                        "favorability": favorability,
                        "label": favorability_to_text(favorability),
                    }
                )
                if len(results) >= max_results:
                    break
            return results

    @staticmethod
    def _profile_signature(profile: Any | None) -> str:
        values = {}
        for field_name in _PROFILE_SIGNATURE_FIELDS:
            value = getattr(profile, field_name, None) if profile is not None else None
            if isinstance(value, (list, tuple, set)):
                value = sorted(str(item) for item in value)
            values[field_name] = "" if value is None else str(value)
        payload = json.dumps(values, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    @staticmethod
    def _snapshot_archive_signature(text: str | None) -> str:
        return hashlib.sha256(str(text or "").encode("utf-8")).hexdigest()

    async def _snapshot_entry(
        self,
        user_id: str,
        profile: Any | None,
        *,
        track_archive: bool,
    ) -> dict[str, Any]:
        archive_text = await self._fetch_user_archive(user_id) if track_archive else None
        return {
            "favorability": int(getattr(profile, "favorability", 0) or 0),
            "profile_hash": self._profile_signature(profile),
            "archive_hash": self._snapshot_archive_signature(archive_text) if track_archive else "",
            "archive_tracked": bool(track_archive),
        }

    async def capture_injected_user_snapshot(
        self,
        conversation_kind: str,
        conversation_id: str | int,
        *,
        message_queue: Any | None = None,
        include_group_archives: bool = False,
    ) -> dict[str, dict[str, Any]]:
        """记录本次提示词注入时的用户资料/好感度基线，供后续 diff 使用。"""
        kind = str(conversation_kind or "").strip().lower()
        conv_id = str(conversation_id or "").strip()
        if not conv_id:
            return {}
        user_ids: list[str] = []
        if kind == "private":
            user_ids = [conv_id]
        elif kind == "group":
            members = self._collect_group_members_from_queue(conv_id, message_queue, window=20)
            for member in members or []:
                uid = getattr(member, "user_id", None)
                if uid is not None:
                    user_ids.append(str(uid))
        if not user_ids:
            return {}

        snapshot: dict[str, dict[str, Any]] = {}
        seen: set[str] = set()
        for raw_id in user_ids:
            key = self._user_key(raw_id) or raw_id
            if key in seen:
                continue
            seen.add(key)
            track_archive = kind == "private" or bool(include_group_archives)
            profile = await self.get_user(key)
            snapshot[key] = await self._snapshot_entry(
                key, profile, track_archive=track_archive
            )
        return snapshot

    async def diff_injected_user_snapshot(
        self,
        snapshot: dict[str, dict[str, Any]],
    ) -> tuple[list[str], dict[str, dict[str, Any]]]:
        """对比当前存储与注入基线；返回需要注入的提示行与更新后的基线。"""
        if not snapshot:
            return [], dict(snapshot or {})
        lines: list[str] = []
        updated: dict[str, dict[str, Any]] = {}
        for user_id, entry in snapshot.items():
            profile = await self.get_user(user_id)
            track_archive = bool(entry.get("archive_tracked"))
            current = await self._snapshot_entry(
                user_id, profile, track_archive=track_archive
            )
            updated[user_id] = current
            name = escape_prompt_text(
                getattr(profile, "nick_name", None) or display_user_id(user_id)
            )
            identity = escape_prompt_text(profile_identity(user_id))
            old_favorability = int(entry.get("favorability", 0) or 0)
            new_favorability = int(current.get("favorability", 0) or 0)
            if new_favorability != old_favorability:
                lines.append(
                    f"{name}（{identity}）的好感度已从 "
                    f"{favorability_to_text(old_favorability)}({old_favorability}) 更新为 "
                    f"{favorability_to_text(new_favorability)}({new_favorability})。"
                )
            if current.get("profile_hash") != entry.get("profile_hash"):
                lines.append(
                    f"{name}（{identity}）的用户档案资料已发生变化，"
                    "可调用 user_profile__read_user_info 按需查看。"
                )
            if track_archive and current.get("archive_hash") != entry.get("archive_hash"):
                lines.append(
                    f"{name}（{identity}）的长期档案已发生变化，"
                    "可调用 archive_crud__read_archive 按需查看"
                    "（table_name 优先 user_summary，缺失时用 user_profile）。"
                )
        return lines, updated

    async def update_user_remark(self, user_id: str | int, remark: str | None) -> Any | None:
        user_id_str = self._user_key(user_id)
        remark_text = str(remark or "").strip()
        async with self._uow_factory() as uow:
            await uow.profiles.upsert_user(user_id_str, remark=remark_text)
            await uow.commit()
            return await uow.profiles.get_user(user_id_str)

    async def update_user_avatar_analysis(
        self,
        user_id: str | int,
        avatar_analysis: str | None,
    ) -> Any | None:
        user_id_str = self._user_key(user_id)
        avatar_text = str(avatar_analysis or "").strip()
        async with self._uow_factory() as uow:
            await uow.profiles.upsert_user(user_id_str, avatar_analysis=avatar_text)
            await uow.commit()
            return await uow.profiles.get_user(user_id_str)

    async def update_favorability(
        self,
        user_id: str | int,
        change: int,
        *,
        reason: str = "",
        max_change: int = 5,
        min_value: int = FAVORABILITY_MIN,
        max_value: int = FAVORABILITY_MAX,
    ) -> dict[str, Any]:
        """增量调整好感度；只有持久化成功才返回实际变更。

        CAS 失败或 SQLite 锁冲突时重放整个事务，而不是在回滚后仅重试
        commit。每次重读当前值，因此并发回复/摘要任务不会覆盖彼此的增量。
        """
        user_id_str = self._user_key(user_id).strip()
        if not user_id_str:
            raise ValueError("user_id 不能为空")
        requested = int(change)
        limit = max(0, int(max_change))
        delta = max(-limit, min(limit, requested))
        lo, hi = int(min_value), int(max_value)
        last_error: Exception | None = None
        for attempt in range(_FAVORABILITY_UPDATE_ATTEMPTS):
            committed = False
            try:
                async with self._uow_factory() as uow:
                    record = await uow.profiles.get_user(user_id_str)
                    before = int(getattr(record, "favorability", 0) or 0)
                    after = clamp_favorability(before + delta, min_val=lo, max_val=hi)
                    updated = await uow.profiles.compare_and_set_user_favorability(
                        user_id_str,
                        expected=before if record is not None else None,
                        value=after,
                    )
                    if updated:
                        await uow.commit()
                        committed = True
                        break
                    await uow.rollback()
            except Exception as exc:
                # 会话关闭失败不能重放已经提交的增量，即使错误文本像锁冲突。
                if committed or not _is_locked_error(exc):
                    raise
                last_error = exc
            if attempt + 1 < _FAVORABILITY_UPDATE_ATTEMPTS:
                # 不把同一批冲突者固定唤醒到同一个时刻；重试仍有明确上限。
                delay = min(0.01 * (2 ** attempt), 0.2)
                await asyncio.sleep(random.uniform(delay / 2, delay))
        else:
            raise RuntimeError("好感度更新遇到并发冲突，请稍后重试") from last_error

        effective = after - before
        self._logger.info(
            "好感度已调整", user_id=user_id_str, before=before, after=after,
            change=effective, reason=reason,
        )
        return {
            "user_id": user_id_str,
            "before": before,
            "after": after,
            "change": effective,
            "label": favorability_to_text(after),
            "reason": reason,
        }

    async def update_user_favorability(
        self,
        user_id: str | int,
        favorability: int,
    ) -> Any | None:
        user_id_str = self._user_key(user_id)
        async with self._uow_factory() as uow:
            await uow.profiles.upsert_user(user_id_str, favorability=favorability)
            await uow.commit()
            return await uow.profiles.get_user(user_id_str)

    async def get_group_name(self, group_id: str | int) -> str:
        group = await self.get_group(group_id)
        if group is not None and getattr(group, "group_name", None):
            return str(group.group_name)
        mapped_group = group_number_for(group_id)
        return f"群聊{mapped_group or group_id}"

    async def get_user_name(self, user_id: str | int) -> str:
        """用户可读昵称：nick_name → long_nick → QQ:{id}。

        与 get_group_name 对齐：**纯 DB 查询，不走任何 OneBot API**。
        （adapter 侧的 get_group_name 会在缓存未命中时调 get_group_list/get_group_info，
        面板每 5s 轮询一次，用它就会造出新的周期性 API 调用 —— 见 features/spec(3) §2.6。）
        """
        user = await self.get_user(user_id)
        name = str(getattr(user, "nick_name", "") or "").strip()
        if not name:
            name = str(getattr(user, "long_nick", "") or "").strip()
        return name or display_user_id(user_id)

    async def render_group_owner_text(
        self,
        group_id: str | int,
        message_queue: Any | None = None,
    ) -> str:
        """获取群主信息文本：'群主：name（QQ：123456）'，从队列或 API 动态查找。"""
        members = None

        # 先从消息队列中查找（轻量，无 API 调用）
        members = self._collect_group_members_from_queue(group_id, message_queue)

        # 队列中找不到则调用 API（群 ID 原样传：OneBot 数字 / 官方 openid）
        if not members and identity_text(group_id):
            try:
                response = await self._adapter_call(
                    self._adapter.get_group_member_list(group_id),
                    action="get_group_member_list",
                    group_id=str(group_id),
                )
                members = response.data if response and response.data else []
            except Exception:
                pass

        if members:
            for member in members:
                role = _normalize_role(getattr(member, "role", None))
                if role == "owner":
                    user_id = getattr(member, "user_id", None)
                    if user_id is None:
                        continue
                    card = getattr(member, "card", None)
                    nickname = getattr(member, "nickname", None)
                    name = card or nickname or display_user_id(user_id)
                    # 群昵称/昵称是用户可控文本，直接拼进提示词会破坏区块结构
                    return (
                        f"群主：{escape_prompt_text(name)}"
                        f"（{profile_identity(user_id)}）"
                    )

        return ""

    async def render_group_member_list(
        self,
        group_id: str | int,
        message_queue: Any | None = None,
        *,
        archive_fetch_window: int | None = None,
        include_archives: bool = False,
    ) -> str:
        """渲染群成员列表。

        include_archives 默认 False：不注入群员档案（只注入群档案），
        由 agent 用 archive_crud__read_archive 按需读取，避免每次回复都
        把窗口内所有群员的档案塞进提示词。
        """
        members = self._collect_group_members_from_queue(
            group_id, message_queue, window=archive_fetch_window,
        )
        if members is None:
            try:
                response = await self._adapter_call(
                    self._adapter.get_group_member_list(group_id),
                    action="get_group_member_list",
                    group_id=str(group_id),
                )
            except Exception as exc:
                # 成员列表只是增强信息：API 异常不能把整轮提示词构建带崩
                self._logger.warning(
                    "获取群成员列表失败，跳过成员信息",
                    group_id=str(group_id),
                    error_type=type(exc).__name__,
                )
                response = None
            members = response.data if response and response.data else []

        lines: list[str] = []
        for index, member in enumerate(members, start=1):
            user_id = getattr(member, "user_id", None)
            if user_id is None:
                continue
            profile = await self.ensure_user_profile(
                user_id,
                observed_fields=self._observed_fields_from_group_member(member),
            )
            archive_text = (
                await self._fetch_user_archive(str(user_id)) if include_archives else None
            )
            rendered = self._format_group_member_line(index, member, profile, archive_text=archive_text)
            if rendered:
                lines.append(rendered)
        return "\n".join(lines)

    async def render_specific_members(
        self,
        user_ids: list[str | int],
        *,
        include_archives: bool = False,
    ) -> str:
        """为指定的用户ID列表渲染群成员文本，用于挂起恢复时补充新成员信息。

        include_archives 默认 False，与群聊提示词一致：不注入群员档案，
        由 agent 按需读取。
        """
        lines: list[str] = []
        for index, user_id in enumerate(user_ids, start=1):
            profile = await self.ensure_user_profile(str(user_id))
            archive_text = (
                await self._fetch_user_archive(str(user_id)) if include_archives else None
            )
            member = SimpleNamespace(
                user_id=identity_text(user_id),
                nickname=getattr(profile, "nick_name", None),
                card=None,
                sex=getattr(profile, "sex", None),
                role=None,
            )
            rendered = self._format_group_member_line(index, member, profile, archive_text=archive_text)
            if rendered:
                lines.append(rendered)
        return "\n".join(lines)

    async def render_bot_group_admin_status(
        self,
        group_id: str | int,
        bot_account: str | int,
        message_queue: Any | None = None,
    ) -> str:
        is_admin = await self.is_bot_group_admin(
            group_id,
            bot_account,
            message_queue=message_queue,
        )
        return "你是该群管理员" if is_admin else "你不是该群管理员"

    async def is_bot_group_admin(
        self,
        group_id: str | int,
        bot_account: str | int,
        *,
        message_queue: Any | None = None,
    ) -> bool:
        role = await self._get_bot_group_role(group_id, bot_account, message_queue=message_queue)
        return role in {"owner", "admin"}

    async def render_friend_info(
        self,
        user_id: str | int,
        *,
        profile: Any | None = None,
    ) -> str:
        if profile is None:
            profile = await self.ensure_user_profile(user_id)
        archive_text = await self._fetch_user_archive(str(user_id))
        return self._format_friend_info_line(str(user_id), profile, archive_text=archive_text)

    async def _fetch_user_archive(self, user_id: str) -> str | None:
        """读个人记忆:优先受限 summary(user_summary),回退全量档案(user_profile)。

        超长时截取开头部分(前 limit 字符)并附分页查阅引导;完整内容
        由模型用 archive_crud__read_archive 的 offset 参数按页读取。
        """
        if self._archive_memory_service is None:
            return None
        limit = self._user_archive_max_chars()
        key = self._user_key(user_id)
        for table in ("user_summary", "user_profile"):
            try:
                item = await self._archive_memory_service.get(table, key)
            except Exception:
                continue
            if item is not None and item.value:
                value = item.value.strip()
                if limit > 0 and len(value) > limit:
                    head = value[:limit]
                    return (
                        f"[记忆较长(共{len(value)}字),以下为开头部分]\n"
                        f"{head}\n"
                        "[完整记忆用 archive_crud__read_archive 按需读取:"
                        "先 mode='outline' 看大纲,再 offset 分页读正文;"
                        "offset 为负数时从尾部向前翻页(越后的内容越新)]"
                    )
                return value
        return None

    def _user_archive_max_chars(self) -> int:
        archive = getattr(
            getattr(getattr(self._config, "agent", None), "memory", None),
            "archive",
            None,
        )
        if archive is not None:
            limit = getattr(archive, "max_chars", None)
            if isinstance(limit, int) and limit > 0:
                return limit
        return 500

    @staticmethod
    def _collect_group_members_from_queue(
        group_id: str | int,
        message_queue: Any | None,
        *,
        window: int | None = None,
    ) -> list[Any] | None:
        if message_queue is None:
            return None

        queue_key = str(group_id)

        # When a window is configured, only scan the newest N messages
        # (by weighted count: pokes = 0.2, etc.) instead of the full queue.
        if window is not None:
            recent_messages = getattr(message_queue, "get_recent_messages", None)
            recent_sender_ids_method = getattr(message_queue, "get_recent_sender_ids", None)
            if recent_messages is not None and recent_sender_ids_method is not None:
                messages = recent_messages(queue_key, float(window))
                sender_ids = recent_sender_ids_method(queue_key, float(window))

                members_by_user: dict[str, dict[str, Any]] = {}
                ordered_user_ids: list[str] = []

                # Build member entries from recent messages (richest sender info)
                for message in messages:
                    user_id = getattr(message, "user_id", None)
                    if user_id is None:
                        continue
                    user_id_str = str(user_id)
                    existing = members_by_user.get(user_id_str)
                    sender = getattr(message, "sender", None)

                    if existing is None:
                        members_by_user[user_id_str] = {
                            "user_id": user_id,
                            "nickname": getattr(sender, "nickname", None) if sender else None,
                            "card": getattr(sender, "card", None) if sender else None,
                            "sex": getattr(sender, "sex", None) if sender else None,
                            "role": getattr(sender, "role", None) if sender else None,
                        }
                        ordered_user_ids.append(user_id_str)
                    else:
                        # Enrich existing entry with any missing sender fields
                        if sender is not None:
                            for field in ("nickname", "card", "sex", "role"):
                                val = getattr(sender, field, None)
                                if val is not None and existing.get(field) is None:
                                    existing[field] = val

                # Add poke/reaction senders not already covered
                for user_id in sender_ids:
                    user_id_str = str(user_id)
                    if user_id_str not in members_by_user:
                        members_by_user[user_id_str] = {
                            "user_id": user_id,
                            "nickname": None,
                            "card": None,
                            "sex": None,
                            "role": None,
                        }
                        ordered_user_ids.append(user_id_str)

                return [
                    SimpleNamespace(**members_by_user[uid])
                    for uid in ordered_user_ids
                ]

        # Fallback: scan the full queue (current behaviour)
        try:
            entries = list(message_queue[queue_key])
        except Exception:
            return None

        members_by_user: dict[str, dict[str, Any]] = {}
        ordered_user_ids: list[str] = []
        for message in entries:
            user_id = getattr(message, "user_id", None)
            if user_id is None:
                continue

            user_id_str = str(user_id)
            if user_id_str not in members_by_user:
                members_by_user[user_id_str] = {
                    "user_id": user_id,
                    "nickname": None,
                    "card": None,
                    "sex": None,
                    "role": None,
                }
                ordered_user_ids.append(user_id_str)

            sender = getattr(message, "sender", None)
            if sender is None:
                continue

            nickname = getattr(sender, "nickname", None)
            if nickname:
                members_by_user[user_id_str]["nickname"] = nickname

            card = getattr(sender, "card", None)
            if card:
                members_by_user[user_id_str]["card"] = card

            sex = getattr(sender, "sex", None)
            if sex is not None:
                members_by_user[user_id_str]["sex"] = sex

            role = getattr(sender, "role", None)
            if role is not None:
                members_by_user[user_id_str]["role"] = role

        return [
            SimpleNamespace(**members_by_user[user_id])
            for user_id in ordered_user_ids
        ]

    async def _get_bot_group_role(
        self,
        group_id: str | int,
        bot_account: str | int,
        *,
        message_queue: Any | None = None,
    ) -> str | None:
        group_text = identity_text(group_id)
        bot_text = identity_text(bot_account)
        if not group_text or not bot_text:
            return None

        getter = getattr(self._adapter, "get_group_member_info", None)
        if getter is not None:
            try:
                response = await self._adapter_call(
                    getter(group_text, bot_text),
                    action="get_group_member_info",
                    group_id=str(group_id),
                    bot_account=str(bot_account),
                )
                role = _normalize_role(getattr(getattr(response, "data", None), "role", None))
                if role:
                    return role
            except Exception as exc:
                self._logger.warning(
                    "查询 Bot 群成员信息失败",
                    group_id=str(group_id),
                    bot_account=str(bot_account),
                    error=str(exc),
                )

        try:
            response = await self._adapter_call(
                self._adapter.get_group_member_list(group_text),
                action="get_group_member_list",
                group_id=str(group_id),
            )
            role = _find_member_role(getattr(response, "data", None), bot_account)
            if role:
                return role
        except Exception as exc:
            self._logger.warning(
                "查询群成员列表失败",
                group_id=str(group_id),
                bot_account=str(bot_account),
                error=str(exc),
            )

        members = self._collect_group_members_from_queue(group_id, message_queue)
        return _find_member_role(members, bot_account)

    def _needs_refresh(self, profile: Any) -> bool:
        if not getattr(self._config.chat, "enable_periodic_user_info_update", False):
            return False

        fetched_at = _normalize_datetime(getattr(profile, "fetched_at", None))
        if fetched_at is None:
            return True

        interval_days = max(1, int(getattr(self._config.chat, "user_info_update_interval_days", 7)))
        return now_utc() - fetched_at >= timedelta(days=interval_days)

    async def _merge_observed_fields(
        self,
        user_id: str,
        profile: Any,
        observed_fields: dict[str, Any],
    ) -> Any:
        changed_fields: dict[str, Any] = {}
        for field_name, value in observed_fields.items():
            if value in (None, ""):
                continue
            current = getattr(profile, field_name, None)
            if current in (None, "") and value != current:
                changed_fields[field_name] = value

        if not changed_fields:
            return profile

        async with self._uow_factory() as uow:
            await uow.profiles.upsert_user(
                user_id,
                **changed_fields,
                fetched_at=getattr(profile, "fetched_at", None),
            )
            await uow.commit()
            return await uow.profiles.get_user(user_id)

    async def _refresh_user_profile(
        self,
        user_id: str,
        *,
        canonical_id: str | None = None,
        observed_fields: Optional[dict[str, Any]] = None,
        current_profile: Any | None = None,
    ) -> Any | None:
        # 适配器必须用平台原始 ID（QQ号/openid）拉资料；落库统一用 canonical_id。
        key = canonical_id or self._user_key(user_id)
        try:
            response = await self._adapter_call(
                self._adapter.get_stranger_info(identity_text(user_id)),
                action="get_stranger_info",
                user_id=user_id,
            )
        except Exception as exc:
            self._logger.warning("刷新用户信息失败", user_id=user_id, error=str(exc))
            return await self.get_user(key)

        data = getattr(response, "data", None)
        fields = self._build_user_fields(
            data,
            observed_fields=observed_fields,
            current_profile=current_profile,
        )
        fields["fetched_at"] = now_utc()

        async with self._uow_factory() as uow:
            await uow.profiles.upsert_user(key, **fields)
            await uow.commit()
            return await uow.profiles.get_user(key)

    @staticmethod
    def _build_user_fields(
        data: Any,
        *,
        observed_fields: Optional[dict[str, Any]] = None,
        current_profile: Any | None = None,
    ) -> dict[str, Any]:
        fields: dict[str, Any] = {}
        current_values = current_profile.__dict__ if current_profile is not None else {}
        if observed_fields:
            fields.update({k: v for k, v in observed_fields.items() if v not in (None, "")})

        if data is None:
            for key in ("relation_ship", "profile", "known_gender", "birthday", "avatar_analysis"):
                if key not in fields and current_values.get(key) not in (None, ""):
                    fields[key] = current_values[key]
            return fields

        fields.update(
            {
                "nick_name": getattr(data, "nickname", None) or fields.get("nick_name") or current_values.get("nick_name") or "",
                "sex": getattr(getattr(data, "sex", None), "value", getattr(data, "sex", None)) or fields.get("sex") or current_values.get("sex") or "",
                "age": getattr(data, "age", None) or current_values.get("age"),
                "city": getattr(data, "city", None) or current_values.get("city") or "",
                "country": getattr(data, "country", None) or current_values.get("country") or "",
                "long_nick": getattr(data, "long_nick", None) or current_values.get("long_nick") or "",
                "remark": getattr(data, "remark", None) or fields.get("remark") or current_values.get("remark") or "",
                "relation_ship": fields.get("relation_ship") or current_values.get("relation_ship") or "",
                "profile": fields.get("profile") or current_values.get("profile") or "",
                "known_gender": fields.get("known_gender") or current_values.get("known_gender") or "",
                "avatar_analysis": fields.get("avatar_analysis") or current_values.get("avatar_analysis") or "",
                "labs": ",".join(getattr(data, "labs", None) or []) or current_values.get("labs") or "",
            }
        )

        birthday_year = getattr(data, "birthday_year", None)
        birthday_month = getattr(data, "birthday_month", None)
        birthday_day = getattr(data, "birthday_day", None)
        if birthday_year and birthday_month and birthday_day:
            fields["birthday"] = f"{birthday_year}-{birthday_month}-{birthday_day}"
        elif "birthday" not in fields:
            fields["birthday"] = current_values.get("birthday") or ""

        return fields

    @staticmethod
    def _observed_fields_from_group_member(member: Any) -> dict[str, Any]:
        return {
            "nick_name": getattr(member, "nickname", None),
            "sex": getattr(getattr(member, "sex", None), "value", getattr(member, "sex", None)),
        }

    @staticmethod
    def _build_qq_profile_segment(profile: Any | None) -> str | None:
        """构建带免责声明的精简 QQ 资料信息片段。

        这些字段由 QQ 用户自行填写，可能不准确。
        """
        if profile is None:
            return None

        parts: list[str] = []

        age = getattr(profile, "age", None)
        if age is not None and str(age).strip():
            parts.append(f"年龄:{age}")

        birthday = getattr(profile, "birthday", None)
        if birthday and str(birthday).strip():
            parts.append(f"生日:{birthday}")

        country = getattr(profile, "country", None)
        city = getattr(profile, "city", None)
        location_parts: list[str] = []
        if country and str(country).strip():
            location_parts.append(str(country).strip())
        if city and str(city).strip():
            location_parts.append(str(city).strip())
        if location_parts:
            parts.append(f"所在地:{' '.join(location_parts)}")

        long_nick = getattr(profile, "long_nick", None)
        if long_nick and str(long_nick).strip():
            parts.append(f"个性签名:{long_nick}")

        labs = getattr(profile, "labs", None)
        if labs and str(labs).strip():
            parts.append(f"标签:{labs}")

        relation_ship = getattr(profile, "relation_ship", None)
        if relation_ship and str(relation_ship).strip():
            parts.append(f"情感状态:{relation_ship}")

        if not parts:
            return None

        return f"QQ个人资料({','.join(parts)})(注意:以上信息由QQ用户自行填写,未必真实)"

    @staticmethod
    def _format_group_member_line(
        index: int,
        member: Any,
        profile: Any | None,
        *,
        archive_text: str | None = None,
    ) -> str:
        user_id = getattr(member, "user_id", None)
        if user_id is None:
            return ""

        # 昵称/群昵称/备注都是用户可控文本：统一走 escape_prompt_text，避免
        # `</群友_1>` 之类的值闭合区块、把内容顶到区块外（fix(12) §4.9）。
        nickname = escape_prompt_text(
            getattr(member, "nickname", None)
            or getattr(profile, "nick_name", None)
            or display_user_id(user_id)
        )
        remark = escape_prompt_text(getattr(profile, "remark", None))
        nickname_part = f"昵称:{nickname}"
        if remark:
            nickname_part += f"(你对Ta的备注:{remark})"

        segments = [nickname_part]
        card = escape_prompt_text(getattr(member, "card", None))
        if card:
            segments.append(f"群昵称:{card}")
        segments.append(profile_identity(user_id))

        qq_gender = _sex_to_text(getattr(member, "sex", None)) or _sex_to_text(getattr(profile, "sex", None))
        if qq_gender:
            segments.append(f"QQ登记的性别:{qq_gender}")

        known_gender = _sex_to_text(getattr(profile, "known_gender", None)) or (
            getattr(profile, "known_gender", None) if getattr(profile, "known_gender", None) else None
        )
        if known_gender:
            segments.append(f"Ta告诉你的性别:{known_gender}")

        profile_text = getattr(profile, "profile", None)
        if profile_text:
            segments.append(f"你对Ta的印象:{profile_text}")

        avatar_analysis = getattr(profile, "avatar_analysis", None)
        if avatar_analysis:
            segments.append(f"头像记忆:{avatar_analysis}")

        qq_profile = UserProfileService._build_qq_profile_segment(profile)
        if qq_profile:
            segments.append(qq_profile)

        favorability = getattr(profile, "favorability", 0) or 0
        favorability_label = favorability_to_text(favorability)
        segments.append(f"好感度:{favorability_label}({favorability})")

        if archive_text:
            segments.append(f"你记得关于Ta的信息:{escape_prompt_text(archive_text)}")

        return f"<群友_{index}>{','.join(segments)}</群友_{index}>"

    @staticmethod
    def _format_friend_info_line(
        user_id: str,
        profile: Any | None,
        *,
        archive_text: str | None = None,
    ) -> str:
        nickname = getattr(profile, "nick_name", None) or display_user_id(user_id)
        remark = getattr(profile, "remark", None)
        nickname_part = f"昵称:{nickname}"
        if remark:
            nickname_part += f"(你对Ta的备注:{remark})"

        segments = [nickname_part, profile_identity(user_id)]

        qq_gender = _sex_to_text(getattr(profile, "sex", None))
        if qq_gender:
            segments.append(f"QQ登记的性别:{qq_gender}")

        known_gender = _sex_to_text(getattr(profile, "known_gender", None)) or (
            getattr(profile, "known_gender", None) if getattr(profile, "known_gender", None) else None
        )
        if known_gender:
            segments.append(f"Ta告诉你的性别:{known_gender}")

        profile_text = getattr(profile, "profile", None)
        if profile_text:
            segments.append(f"你对Ta的印象:{profile_text}")

        avatar_analysis = getattr(profile, "avatar_analysis", None)
        if avatar_analysis:
            segments.append(f"头像记忆:{avatar_analysis}")

        qq_profile = UserProfileService._build_qq_profile_segment(profile)
        if qq_profile:
            segments.append(qq_profile)

        favorability = getattr(profile, "favorability", 0) or 0
        favorability_label = favorability_to_text(favorability)
        segments.append(f"好感度:{favorability_label}({favorability})")

        if archive_text:
            segments.append(f"你记得关于Ta的信息:{archive_text}")

        return f"<聊天对象>{','.join(segments)}</聊天对象>"


def _normalize_role(value: object) -> str | None:
    role = getattr(value, "value", value)
    if role is None:
        return None
    role_text = str(role).strip().lower()
    return role_text or None


def _find_member_role(members: Any, bot_account: object) -> str | None:
    """在成员列表里找 Bot 自己的角色：ID 按字符串比较，映射到同一真实 QQ 也算。"""
    if not members:
        return None
    target = identity_text(bot_account)
    target_qq = qq_for_user(bot_account) if target else None
    for member in members:
        user_text = identity_text(getattr(member, "user_id", None))
        if not user_text:
            continue
        if user_text == target or (target_qq is not None and qq_for_user(user_text) == target_qq):
            return _normalize_role(getattr(member, "role", None))
    return None
