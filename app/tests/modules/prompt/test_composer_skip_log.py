"""build_system 不应对 per_round 块记“跳过”：它们由编排器按本轮能力追加。"""

from __future__ import annotations

from neobot_app.prompt.blocks import BLOCKS, Stage
from neobot_app.prompt.composer import PromptComposer, make_context
from neobot_app.prompt.context import Scope


class RecordingLogger:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    def debug(self, message: str, **fields) -> None:
        self.calls.append((message, fields))

    def info(self, message: str, **fields) -> None:
        pass

    def warning(self, message: str, **fields) -> None:
        pass

    def error(self, message: str, **fields) -> None:
        pass


def _per_round_ids() -> set[str]:
    return {
        block.id
        for block in BLOCKS
        if block.stage is Stage.SYSTEM_APPEND and block.per_round
    }


def test_per_round_blocks_are_not_reported_as_skipped(prompt_store, bot_config) -> None:
    logger = RecordingLogger()
    composer = PromptComposer(prompt_store, logger)
    ctx = make_context(config=bot_config, store=prompt_store, scope=Scope.GROUP)

    system = composer.build_system(ctx)

    skipped_ids = {block_id for block_id, _reason in system.skipped}
    assert not (skipped_ids & _per_round_ids())
    logged = {
        entry["id"]
        for _message, fields in logger.calls
        for entry in fields.get("blocks", [])
        if isinstance(entry, dict)
    }
    assert not (logged & _per_round_ids())

    # 真正的稳定块跳过仍要记录（adaptive_text 未提供）。
    assert ("adaptive_prompt", "缺少运行时内容 adaptive_text") in system.skipped


def test_per_round_blocks_still_render_on_orchestrator_path(prompt_store, bot_config) -> None:
    composer = PromptComposer(prompt_store)
    ctx = make_context(
        config=bot_config,
        store=prompt_store,
        scope=Scope.GROUP,
        dynamic={"skill_instructions": "- balance_query: 余额查询"},
        features={"agent_mode": True},
    )

    assert "balance_query" in composer.render_status_text("skill_index", ctx)
