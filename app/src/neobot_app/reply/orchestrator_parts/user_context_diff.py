"""用户档案/好感度周期 diff：每 2 小时对比注入基线并追加更新提示。"""
from __future__ import annotations

from typing import Any

from neobot_app.time_context import epoch_seconds

from .agent_state import AgentLoopState

#: 用户档案/好感度 diff 周期（秒）
USER_CONTEXT_DIFF_INTERVAL_SECONDS = 2 * 60 * 60.0


class UserContextDiffMixin:
    def _user_context_profile_service(self) -> Any:
        prompt_builder = getattr(self, "_prompt_builder", None)
        return getattr(prompt_builder, "_profile_service", None)

    async def _init_user_context_snapshot(
        self,
        event: Any,
        queue_copy: Any,
        queue_key: str,
        state: AgentLoopState,
        *,
        now: float | None = None,
    ) -> None:
        """在管线重建点记录注入的用户资料/好感度基线并开始计时。"""
        service = self._user_context_profile_service()
        capture = getattr(service, "capture_injected_user_snapshot", None)
        state.user_profile_diff_checked_at = epoch_seconds() if now is None else float(now)
        if not callable(capture):
            state.user_profile_snapshot = {}
            return
        ref = getattr(event, "conversation_ref", None)
        kind = str(getattr(ref, "kind", "") or ("group" if state.is_group else "private"))
        inject_member_archives = False
        inject_check = getattr(self, "_inject_member_archives", None)
        if callable(inject_check):
            try:
                inject_member_archives = bool(inject_check())
            except Exception:
                inject_member_archives = False
        try:
            state.user_profile_snapshot = await capture(
                kind,
                queue_key,
                message_queue=queue_copy,
                include_group_archives=inject_member_archives,
            )
        except Exception as exc:
            state.user_profile_snapshot = {}
            logger = getattr(self, "_logger", None)
            if logger is not None:
                logger.warning(
                    "记录用户档案快照失败，周期 diff 暂不可用",
                    error_type=type(exc).__name__,
                    error=str(exc),
                )

    async def _user_context_diff_dynamic(
        self,
        event: Any,
        queue_key: str,
        state: AgentLoopState,
        *,
        now: float | None = None,
    ) -> dict[str, Any]:
        """到 2 小时周期时对比数据库当前值，返回 RUNTIME_DATA 动态文本。"""
        service = self._user_context_profile_service()
        diff = getattr(service, "diff_injected_user_snapshot", None)
        snapshot = getattr(state, "user_profile_snapshot", None) or {}
        if not callable(diff) or not snapshot:
            return {}
        current = epoch_seconds() if now is None else float(now)
        last_checked = getattr(state, "user_profile_diff_checked_at", None)
        if last_checked is None:
            state.user_profile_diff_checked_at = current
            return {}
        if current - float(last_checked) < USER_CONTEXT_DIFF_INTERVAL_SECONDS:
            return {}
        state.user_profile_diff_checked_at = current
        try:
            lines, updated = await diff(snapshot)
        except Exception as exc:
            logger = getattr(self, "_logger", None)
            if logger is not None:
                logger.warning(
                    "用户档案周期 diff 失败，下个周期重试",
                    error_type=type(exc).__name__,
                    error=str(exc),
                )
            return {}
        state.user_profile_snapshot = updated
        if not lines:
            return {}
        text = "<用户信息更新>\n" + "\n".join(f"- {line}" for line in lines) + "\n</用户信息更新>"
        record_debug = getattr(self, "_record_debug", None)
        if callable(record_debug):
            record_debug(
                "user_context_diff_injected",
                event,
                queue_key=queue_key,
                lines=lines,
            )
        return {"user_context_update_text": text}
