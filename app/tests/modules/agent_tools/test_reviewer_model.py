"""审查器模型可配置：agent.tools.reviewer_model 留空用主模型，配了就用那个模型。"""

from __future__ import annotations

from typing import Any

import neobot_chat

from neobot_app.agent_tools.review import resolve_reviewer_provider, reviewer_model_ref
from neobot_app.agent_tools.runtime import AgentToolRuntime
from neobot_app.config.schemas.bot import AgentToolsConfig, BotConfig
from neobot_app.runtime.sandbox_service import SandboxService
from neobot_app.skills import build_all_skills
from neobot_app.skills.sandbox_manager_skill import SandboxManagerSkill


class _Logger:
    def __init__(self) -> None:
        self.warnings: list[tuple[str, dict[str, Any]]] = []

    def warning(self, message: str, **fields: Any) -> None:
        self.warnings.append((message, fields))


class _Provider:
    model = "fallback-model"


class _ReviewerProvider:
    model = "reviewer-model"


def _config_with_reviewer_model(ref: str) -> BotConfig:
    config = BotConfig()
    config.agent.tools.reviewer_model = ref
    return config


def _fake_create_provider(sentinel: Any, calls: list[str] | None = None):
    def _create(model_ref: str) -> Any:
        if calls is not None:
            calls.append(model_ref)
        return sentinel

    return _create


def test_reviewer_model_defaults_to_empty(monkeypatch) -> None:
    assert BotConfig().agent.tools.reviewer_model == ""
    assert AgentToolsConfig().reviewer_model == ""
    assert reviewer_model_ref(BotConfig()) == ""
    assert reviewer_model_ref(None) == ""


def test_reviewer_model_ref_reads_agent_tools_section() -> None:
    assert reviewer_model_ref(_config_with_reviewer_model(" reviewer ")) == "reviewer"
    # 直接给 AgentToolsConfig 也能读（agent_tools runtime 拿到的是这一段）
    assert reviewer_model_ref(AgentToolsConfig(reviewer_model="reviewer")) == "reviewer"


def test_empty_reviewer_model_keeps_fallback_provider(monkeypatch) -> None:
    def _explode(model_ref: str) -> Any:
        raise AssertionError("留空时不该创建审查 provider")

    monkeypatch.setattr(neobot_chat, "create_provider", _explode)
    fallback = _Provider()

    assert resolve_reviewer_provider(BotConfig(), fallback) is fallback
    assert resolve_reviewer_provider(None, fallback) is fallback


def test_configured_reviewer_model_creates_its_own_provider(monkeypatch) -> None:
    calls: list[str] = []
    sentinel = _ReviewerProvider()
    monkeypatch.setattr(neobot_chat, "create_provider", _fake_create_provider(sentinel, calls))

    resolved = resolve_reviewer_provider(
        _config_with_reviewer_model("reviewer-ref"), _Provider()
    )

    assert resolved is sentinel
    assert calls == ["reviewer-ref"]


def test_unknown_reviewer_model_warns_and_falls_back(monkeypatch) -> None:
    def _missing(model_ref: str) -> Any:
        raise RuntimeError(f"Model '{model_ref}' is not registered")

    monkeypatch.setattr(neobot_chat, "create_provider", _missing)
    logger = _Logger()
    fallback = _Provider()

    resolved = resolve_reviewer_provider(
        _config_with_reviewer_model("nope"), fallback, logger=logger
    )

    assert resolved is fallback
    assert len(logger.warnings) == 1
    message, fields = logger.warnings[0]
    assert "审查模型不可用" in message
    assert fields["model_ref"] == "nope"
    assert "not registered" in fields["error"]


def test_agent_tool_runtime_uses_reviewer_model(tmp_path, monkeypatch) -> None:
    sentinel = _ReviewerProvider()
    monkeypatch.setattr(
        neobot_chat, "create_provider", _fake_create_provider(sentinel)
    )
    runtime = AgentToolRuntime(
        SandboxService(tmp_path / "sandbox"),
        state_dir=tmp_path / "agent_tools",
        provider=_Provider(),
        config=AgentToolsConfig(reviewer_model="reviewer-ref"),
    )

    assert runtime.permissions.reviewer is sentinel


def test_agent_tool_runtime_falls_back_without_reviewer_model(tmp_path, monkeypatch) -> None:
    def _explode(model_ref: str) -> Any:
        raise AssertionError("未配置 reviewer_model 时不该创建审查 provider")

    monkeypatch.setattr(neobot_chat, "create_provider", _explode)
    provider = _Provider()
    runtime = AgentToolRuntime(
        SandboxService(tmp_path / "sandbox"),
        state_dir=tmp_path / "agent_tools",
        provider=provider,
        config=AgentToolsConfig(),
    )

    assert runtime.permissions.reviewer is provider


def test_sandbox_manager_skill_uses_reviewer_model(tmp_path, monkeypatch) -> None:
    sentinel = _ReviewerProvider()
    monkeypatch.setattr(neobot_chat, "create_provider", _fake_create_provider(sentinel))
    skill = SandboxManagerSkill(
        sandbox_service=SandboxService(tmp_path / "sandbox"),
        reviewer=_Provider(),
        config=_config_with_reviewer_model("reviewer-ref"),
    )

    assert skill._permissions.reviewer is sentinel


def test_build_all_skills_injects_reviewer_model_into_onebot(tmp_path, monkeypatch) -> None:
    sentinel = _ReviewerProvider()
    monkeypatch.setattr(neobot_chat, "create_provider", _fake_create_provider(sentinel))
    manager = build_all_skills(
        config=_config_with_reviewer_model("reviewer-ref"),
        adapter=object(),
        sandbox_service=SandboxService(tmp_path / "sandbox"),
        agent_provider=_Provider(),
        data_dir=tmp_path,
    )

    assert manager.get("onebot")._reviewer is sentinel
    assert manager.get("agent_tools").runtime.permissions.reviewer is sentinel


def test_build_all_skills_keeps_agent_provider_when_unset(tmp_path, monkeypatch) -> None:
    def _explode(model_ref: str) -> Any:
        raise AssertionError("未配置 reviewer_model 时不该创建审查 provider")

    monkeypatch.setattr(neobot_chat, "create_provider", _explode)
    provider = _Provider()
    manager = build_all_skills(
        config=BotConfig(),
        adapter=object(),
        sandbox_service=SandboxService(tmp_path / "sandbox"),
        agent_provider=provider,
        data_dir=tmp_path,
    )

    assert manager.get("onebot")._reviewer is provider
    assert manager.get("agent_tools").runtime.permissions.reviewer is provider
    assert manager.get("sandbox_manager")._permissions.reviewer is provider


def test_reply_toolset_receives_reviewer_model_provider(monkeypatch) -> None:
    """回复编排器：reviewer 走 _reviewer_provider()，配了就换成审查模型。"""
    from neobot_app.reply.orchestrator_parts.agent_toolset import AgentToolsetMixin

    sentinel = _ReviewerProvider()
    monkeypatch.setattr(neobot_chat, "create_provider", _fake_create_provider(sentinel))

    class _Orchestrator(AgentToolsetMixin):
        pass

    orchestrator = _Orchestrator()
    orchestrator._config = _config_with_reviewer_model("reviewer-ref")
    orchestrator._provider = _Provider()
    orchestrator._logger = _Logger()

    assert orchestrator._reviewer_provider() is sentinel
    # 每轮回复都会装配工具集：缓存命中时不重复创建 provider
    assert orchestrator._reviewer_provider() is sentinel

    orchestrator._config = BotConfig()
    assert orchestrator._reviewer_provider() is orchestrator._provider

    orchestrator._config = _config_with_reviewer_model("reviewer-ref")
    assert orchestrator._reviewer_provider() is sentinel
