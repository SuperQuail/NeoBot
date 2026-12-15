"""提示词片段：运行时 user 块（时间 / 防重复 / 沉默提醒 / 等待指引）与技能渲染。

块的**文本/顺序/启停**由 ``prompt/blocks.py`` + ``prompt/composer.py`` 决定，
本模块只保留：
- 与回复循环强相关的**策略**（沉默提醒的轮次/时间阈值、被 @ 的判定）；
- 对组合器的薄封装（保持 orchestrator 侧的方法名稳定）。

历史上这里有一份 ``getattr(builder, ...)`` 的兼容回退，与 builder 各实现一遍渲染；
现在统一走组合器，回退分支已删除。
"""

from __future__ import annotations

from typing import Any

from neobot_app.prompt.assets import text
from neobot_app.prompt.composer import PromptComposer, make_context
from neobot_app.prompt.context import Scope
from neobot_app.time_context import (
    ELAPSED_BASELINE_MESSAGE,
    ELAPSED_BASELINE_STEP,
    elapsed_since,
    epoch_seconds,
    from_epoch_seconds,
    get_current_time_values,
    time_context_values,
)
from neobot_app.reply.event import ReplyEvent
from ._runtime import monotonic_seconds


def _xml_escape(value: str) -> str:
    return (
        value.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&apos;")
    )


def tail_round_messages(
    owner: Any,
    *,
    dynamic: dict[str, Any] | None = None,
    features: dict[str, bool] | None = None,
    scope: Scope = Scope.GROUP,
) -> list[dict[str, str]]:
    """渲染本轮变化的尾部动态块（@ 提示 / 技能索引 / 允许工具）。

    模块级函数而不是只挂在 mixin 上：只带 ``AgentPromptMixin`` 的最小桩（测试替身、
    部分调用点）没有组合器薄封装，同样要能把尾部动态块渲染出来。
    """
    getter = getattr(owner, "_prompt_composer_service", None)
    composer = (
        getter()
        if callable(getter)
        else PromptComposer(
            getattr(owner, "_prompt_store", None),
            getattr(owner, "_logger", None),
        )
    )
    ctx = make_context(
        config=getattr(owner, "_config", None),
        store=getattr(owner, "_prompt_store", None),
        scope=scope,
        values=dict(get_current_time_values()),
        dynamic=dict(dynamic or {}),
        logger=getattr(owner, "_logger", None),
    )
    ctx.features.update(features or {})
    return composer.build_tail_messages(ctx)


class PromptBlocksMixin:
    # ── 组合器接入 ──

    def _prompt_composer_service(self) -> PromptComposer:
        """惰性取得组合器（orchestrator 已持有 prompt_store/logger）。"""
        composer = getattr(self, "_prompt_composer", None)
        if composer is None:
            composer = PromptComposer(
                getattr(self, "_prompt_store", None),
                getattr(self, "_logger", None),
            )
            self._prompt_composer = composer
        return composer

    def _prompt_template(self, key: str, sub: str = "template") -> str:
        """读取提示词模板：统一走 assets（custom → 内置 → 兜底）。"""
        from neobot_app.prompt.assets import raw_text

        try:
            return raw_text(key, sub, store=getattr(self, "_prompt_store", None))
        except KeyError:
            return ""

    def _prompt_section_enabled(self, key: str, default: bool = True) -> bool:
        store = getattr(self, "_prompt_store", None)
        if store is None:
            return default
        return store.enabled(key, default=default)

    def _runtime_ctx(self, *, scope: Scope = Scope.GROUP, dynamic: dict[str, Any] | None = None):
        dynamic = self._normalize_time_dynamic(dynamic)
        return make_context(
            config=getattr(self, "_config", None),
            store=getattr(self, "_prompt_store", None),
            scope=scope,
            values=dict(get_current_time_values()),
            dynamic=dynamic,
            logger=getattr(self, "_logger", None),
        )

    @staticmethod
    def _normalize_time_dynamic(dynamic: dict[str, Any] | None) -> dict[str, Any]:
        """补齐时间块的运行时取值（兼容不参与节流的旧调用路径）。

        agent 循环自己会给出 ``time_context`` / ``time_context_short`` 与全部占位符
        取值；其它路径（common 单次回复、面板预览）不传这些键，这里退回
        「每次都注入完整时间上下文」的旧行为（旧键 ``time_variant="short"`` 仍被识别）。
        没有管线状态可依据时，经过时长渲染成 ``unavailable``——宁可不写，也不编一个。
        """
        values = dict(dynamic or {})
        if "time_context" not in values and "time_context_short" not in values:
            values["time_context"] = values.get("time_variant") != "short"
        if values.get("time_context") and "time_iso" not in values:
            values.update(time_context_values(turn=1, step=1, elapsed_seconds=None))
        return values

    # ── 运行时注入（阶段顺序由组合器保证） ──

    def _inject_runtime_blocks(
        self,
        messages: list[dict],
        *,
        dynamic: dict[str, Any] | None = None,
        state: Any = None,
    ) -> tuple[str, ...]:
        """按 RUNTIME_DATA → REMINDER → TIME 注入；返回本次实际渲染的块 id。"""
        ctx = self._runtime_ctx(dynamic=dynamic)
        self._prompt_composer_service().inject(messages, ctx, state)
        return tuple(getattr(state, "last_rendered", ())) if state is not None else ()

    # ── 尾部动态块（每轮变化，追加在聊天记录之后） ──

    def _tail_round_messages(
        self,
        *,
        dynamic: dict[str, Any] | None = None,
        features: dict[str, bool] | None = None,
        scope: Scope = Scope.GROUP,
    ) -> list[dict[str, str]]:
        """渲染本轮变化的尾部动态块（@ 提示 / 技能索引 / 允许工具）。

        这些块每轮都可能变，拼进 system 会让消息序列第 0 条逐字节不同、整条请求
        的前缀缓存归零。它们改由这里渲染成 user 消息，由调用方追加在**聊天记录
        之后** —— 旧前缀不动，只有尾部变。
        """
        return tail_round_messages(
            self, dynamic=dynamic, features=features, scope=scope
        )

    def _append_block(
        self,
        messages: list[dict],
        block_id: str,
        *,
        dynamic: dict[str, Any] | None = None,
    ) -> bool:
        """按 id 追加单个块（循环中途的单条提醒），不参与阶段排序。"""
        ctx = self._runtime_ctx(dynamic=dynamic)
        return self._prompt_composer_service().append_block(messages, block_id, ctx)

    # ── 时间上下文（参考 DSH time-context：绝对时刻 + 时区说明 + 经过时长） ──

    def _time_context_due(self, state: Any, *, now: float | None = None) -> bool:
        """本次模型调用前是否该注入一条新的时间上下文。

        节流只看**上一次注入时间**（不是上一次消息时间）：默认 600 秒内最多一条，
        配 0 表示每次模型调用都注入，首次模型调用必注入。时钟回拨（now < 上次注入）
        按「未到时间」处理，不会因回拨而连发。
        """
        last_injected = getattr(state, "time_context_injected_at", None)
        if last_injected is None:
            return True
        interval = self._get_time_context_refresh_seconds()
        if interval <= 0:
            return True
        current = epoch_seconds() if now is None else float(now)
        return (current - float(last_injected)) >= interval

    def _time_context_dynamic(self, state: Any, *, step: int) -> dict[str, Any]:
        """把本次模型调用的时间块取值放进 dynamic（两个 TIME 块互斥）。

        - 到刷新时间（或首次模型调用）：完整时间上下文（绝对时刻 + 时区说明 + 经过时长）；
        - 刷新间隔内：只追加紧凑时间戳（不重复注入完整时间上下文），保证每次模型调用
          都有一条最新时间，且发给 Agno 的增量切片不为空。

        经过时长的基线：本回合第 1 步取「上一条模型可见消息时间」，之后取
        「本回合上一次时间上下文的注入时间」；两类基线都拿不到时由模板渲染成
        ``unavailable``。时钟回拨/负值由 :func:`elapsed_since` 钳到 0。
        """
        now = epoch_seconds()
        short_available = self._prompt_section_enabled(
            "current_time_short"
        ) and bool(self._prompt_template("current_time_short"))
        if short_available and not self._time_context_due(state, now=now):
            return {"time_context": False, "time_context_short": True}
        first_step = step <= 1
        baseline = (
            getattr(state, "time_context_last_message_at", None)
            if first_step
            else getattr(state, "time_context_turn_injected_at", None)
        )
        return {
            "time_context": True,
            "time_context_short": False,
            **time_context_values(
                turn=getattr(state, "time_context_turn", 0) or 1,
                step=step,
                elapsed_seconds=elapsed_since(baseline, now),
                elapsed_baseline=(
                    ELAPSED_BASELINE_MESSAGE if first_step else ELAPSED_BASELINE_STEP
                ),
                moment=from_epoch_seconds(now),
            ),
        }

    @staticmethod
    def _mark_time_context_injected(state: Any, *, now: float | None = None) -> None:
        """记下这次 durable 注入：刷新节流与「同回合下一步的经过时长」都以它为基准。"""
        current = epoch_seconds() if now is None else float(now)
        state.time_context_injected_at = current
        state.time_context_turn_injected_at = current

    # ── 运行时 user 块 ──

    def _at_mention_wait_message(self, event: ReplyEvent) -> dict[str, str] | None:
        """被 @ 触发的那一轮追加的等待指引；其余情况返回 None。

        分工：[at_mention_wait] 与 chat.at_mention_reply_delay_seconds 是同一件事的两半 ——
        本体延迟默认已关（0，被 @ 立即回复），「要不要等对方补充」交给模型自己判断：
        对方没说要我做什么才 wait 五秒。
        走 user 块而不是 system 前缀：它只在本轮出现，混进 system 会让那段稳定前缀
        不再逐字节相同，白白丢掉上下文缓存。
        """
        if event.conversation_ref is None or event.conversation_ref.kind != "group":
            return None
        willing = getattr(self, "_willing_service", None)
        message = event.message
        if willing is None or message is None:
            return None
        try:
            mentioned = bool(willing.is_at_mentioned(message))
        except Exception:
            return None
        if not mentioned:
            return None
        ctx = self._runtime_ctx(dynamic={"at_mention_wait": True})
        return self._prompt_composer_service().build_user_block("at_mention_wait", ctx)

    # ── 沉默提醒（策略 + 文本） ──

    def _nudge_reason(
        self,
        *,
        reply_sent: bool,
        rounds: int,
        next_at: int,
        emitted: int,
        deadline: float,
    ) -> str | None:
        """判断此刻是否需要注入沉默提醒。

        满足轮次或时间任一触发条件时返回原因("rounds" / "seconds"),否则返回 None。
        时间用 monotonic_seconds(),与 120s 活动看门狗语义不同(后者测"两次活动之间的空档")。
        """
        enabled, first_rounds, _repeat_rounds, seconds, max_emitted = self._get_silent_nudge_settings()
        if not enabled or emitted >= max_emitted or reply_sent:
            return None
        if not self._prompt_section_enabled("silent_nudge"):
            # 分区被关闭时既不注入也不刷新记录器,行为回到现状
            return None
        if first_rounds > 0 and rounds >= next_at:
            return "rounds"
        if seconds > 0 and monotonic_seconds() >= deadline:
            return "seconds"
        return None

    def _should_nudge(
        self,
        *,
        reply_sent: bool,
        rounds: int,
        next_at: int,
        emitted: int,
        deadline: float,
    ) -> bool:
        """是否需要注入沉默提醒(_nudge_reason 的布尔形式)。"""
        return (
            self._nudge_reason(
                reply_sent=reply_sent,
                rounds=rounds,
                next_at=next_at,
                emitted=emitted,
                deadline=deadline,
            )
            is not None
        )

    # ── 技能 / 恢复块 ──

    def _render_skills(self, skills: list[Any]) -> str:
        store = getattr(self, "_prompt_store", None)
        lines = [
            text(
                "label_skills",
                "item",
                store=store,
                values={
                    "skill_id": _xml_escape(
                        str(getattr(skill, "qualified_name", None) or skill.name)
                    ),
                    "description": _xml_escape(str(getattr(skill, "description", "") or "")),
                },
            )
            for skill in skills
        ]
        return "\n".join(line for line in lines if line)

    def _render_resume_context(self, new_member_text: str) -> str:
        """渲染群聊挂起恢复的说明文本(模板来自 [group_chat_resume])。"""
        builder = getattr(self, "_prompt_builder", None)
        render = getattr(builder, "build_group_chat_resume_text", None)
        if callable(render):
            return render(new_member_profiles=new_member_text)
        template = self._prompt_template("group_chat_resume")
        values = get_current_time_values()
        values["new_member_profiles"] = new_member_text
        from neobot_app.prompt.render import render_template

        return render_template(template, values)
