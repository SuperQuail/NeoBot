"""0.11.7 -> 0.11.8：配置精简迁移、退役值快照与 OneBot 审查设置合并。"""

from __future__ import annotations

import json
from typing import Any

import pytest

from neobot_app.config.migrations import (
    clean_retired_config_v118,
    migrate_v117_to_v118,
)


@pytest.fixture(autouse=True)
def _backup_dir(monkeypatch, tmp_path):
    backup_dir = tmp_path / "config_backup"
    monkeypatch.setattr(
        "neobot_app.config.model_prune.prune_backup_dir",
        lambda: backup_dir,
    )
    return backup_dir


def _old_config() -> dict[str, Any]:
    return {
        "version": "0.11.7",
        "bot": {"enable_bot_get_married": False},
        "chat": {
            "reply_mode": "agent",
            "friend_description": {"1": "旧私聊描述"},
            "forward_message_display_threshold": 50,
            "forward_message_max_nesting": 10,
            "tool_result_full_keep": 10,
            "silent_nudge_seconds": 45.0,
            "private_chat_reply_delay_seconds": 5.0,
            "emoji_page_size": 50,
            "show_last_reply_markers": True,
            "native_vision_default_image_count": 12,
            "group_Response_coefficient": {"1": 0.5},
            "reply_mode_keep": "keep",
        },
        "message": {"max_length": 1000, "enable_group": True},
        "willing": {"observe_window": 5, "manager_name": "Quail"},
        "agent": {
            "system": {"allowed_work_dirs": ["./Data/"]},
            "file_operation": {"enabled": True},
            "onebot": {"auto_review": False, "review_timeout_seconds": 12.5},
            "problem_solver": {
                "enabled": True,
                "timeout_seconds": 600.0,
                "allow_sandbox_output": True,
                "reasoning_effort": "max",
                "max_tokens": 20480,
            },
            "self_healing": {
                "enabled": True,
                "reasoning_effort": "high",
                "traceback_threshold": 3,
                "max_tokens": 8192,
            },
            "browser": {
                "enabled": True,
                "data_dir": "./data/browser/",
                "hold_max_minutes": 120,
            },
            "sandbox": {
                "enabled": True,
                "scan_interval_seconds": 300,
                "temp_max_age_seconds": 1800,
                "temp_hold_max_minutes": 120,
            },
            "tools": {
                "enabled": True,
                "max_output_bytes": 262144,
                "review_tools_enabled": True,
            },
            "creator": {
                "gallery": {"page_size": 50},
                "emoji": {"page_size": 50, "allow_add": True},
                "drawing": {
                    "background_enabled": True,
                    "max_retries": 1,
                },
            },
            "vision_detect": {"default_conf": 0.35, "default_iou": 0.45},
            "memory": {
                "trigger": {
                    "group_interval": 500,
                    "max_tool_rounds": 20,
                    "max_summary_seconds": 180.0,
                },
                "archive": {"auto_compact_chars": 200, "max_total_chars": 15000},
                "favorability": {
                    "max_change_per_summary": 5,
                    "min_value": -1000,
                    "max_value": 1000,
                },
            },
        },
        "agent_model": {
            "main_agent": 0,
            "creator": 1,
            "memory": 1,
            "chat_interaction": 1,
            "willingness": 1,
            "scheduled_task": 1,
            "archive_summary": 1,
            "self_heal": 1,
        },
        "asr": {"enabled": True, "provider": "siliconflow"},
        "avatars": {
            "enabled": True,
            "refresh_days": 7,
            "keep_days": 90,
        },
        "web_search": {
            "enabled": True,
            "engines": ["bing"],
            "preview_pages_limit": 30,
            "max_search_rounds": 5,
        },
        "bilibili": {
            "enabled": True,
            "live_interaction_at_only": True,
            "login_timeout_seconds": 180,
            "live_interaction_summary_every": 200,
        },
        "tts": {
            "enabled": False,
            "tts_provider": "siliconflow",
            "response_format": "mp3",
            "stream": True,
            "output_dir": "./data/tts",
            "huoshan": {"sample_rate": 24000, "uid": "neo-bot-user", "speaker_id": "s"},
            "reference_voice": {"custom_name": "neo-default-voice", "enabled": False},
        },
        "billing": {"enabled": False, "timeout_ms": 200, "record_detail": True},
        "prompt_optimizations": {
            "cot_enabled": True,
            "gentle_language": True,
            "valuable_reply": True,
        },
    }


def test_migration_removes_retired_keys_and_sections() -> None:
    new = migrate_v117_to_v118(_old_config())

    assert new["version"] == "0.11.8"
    # WIP 开关按用户决定保留
    assert new["bot"]["enable_bot_get_married"] is False

    assert "friend_description" not in new["chat"]
    assert "forward_message_display_threshold" not in new["chat"]
    assert "silent_nudge_seconds" not in new["chat"]
    assert new["chat"]["reply_mode_keep"] == "keep"
    # 旧别名迁到新键
    assert "native_vision_default_image_count" not in new["chat"]
    assert new["chat"]["native_vision_total_image_threshold"] == 12
    assert "group_Response_coefficient" not in new["chat"]
    assert new["chat"]["group_response_coefficient"] == {"1": 0.5}

    assert "max_length" not in new["message"]
    assert new["message"]["enable_group"] is True
    assert "observe_window" not in new["willing"]
    assert new["willing"]["manager_name"] == "Quail"

    agent = new["agent"]
    assert "system" not in agent and "file_operation" not in agent
    # OneBot 审查设置搬进 tools，然后删段
    assert "onebot" not in agent
    assert agent["tools"]["auto_review"] is False
    assert agent["tools"]["review_timeout_seconds"] == 12.5
    assert "max_output_bytes" not in agent["tools"]
    assert agent["problem_solver"]["enabled"] is True
    assert "max_tokens" not in agent["problem_solver"]
    assert "max_tokens" not in agent["self_healing"]
    assert "scan_interval_seconds" not in agent["sandbox"]
    assert "page_size" not in agent["creator"]["gallery"]
    assert "page_size" not in agent["creator"]["emoji"]
    assert "max_retries" not in agent["creator"]["drawing"]
    assert "default_conf" not in agent["vision_detect"]
    assert "auto_compact_chars" not in agent["memory"]["archive"]
    assert "max_summary_seconds" not in agent["memory"]["trigger"]
    assert agent["memory"]["trigger"]["max_tool_rounds"] == 20
    assert "min_value" not in agent["memory"]["favorability"]
    assert agent["memory"]["favorability"]["max_change_per_summary"] == 5

    assert new["agent_model"] == {
        "main_agent": 0,
        "archive_summary": 1,
        "self_heal": 1,
    }
    assert "provider" not in new["asr"]
    assert "refresh_days" not in new["avatars"] and new["avatars"]["enabled"] is True
    assert "preview_pages_limit" not in new["web_search"]
    assert "live_interaction_at_only" not in new["bilibili"]
    assert "response_format" not in new["tts"]
    assert "sample_rate" not in new["tts"]["huoshan"]
    assert "custom_name" not in new["tts"]["reference_voice"]
    assert "record_detail" not in new["billing"]
    assert new["prompt_optimizations"] == {"cot_enabled": True}


def test_migration_writes_snapshot_and_is_idempotent(_backup_dir) -> None:
    once = migrate_v117_to_v118(_old_config())
    snapshot = _backup_dir / "retired_config_0.11.8.json"
    assert snapshot.is_file()
    payload = json.loads(snapshot.read_text(encoding="utf-8"))
    assert payload["version"] == "0.11.8"
    assert payload["removed"]["agent.onebot"]["auto_review"] is False
    assert "chat.friend_description" in payload["removed"]

    first_bytes = snapshot.read_bytes()
    twice = migrate_v117_to_v118(once)
    assert twice == once
    assert snapshot.read_bytes() == first_bytes


def test_clean_retired_config_returns_false_when_clean() -> None:
    assert clean_retired_config_v118({"version": "0.11.8", "chat": {"reply_mode": "agent"}}) is False


def test_clean_retired_config_removes_summary_budget_from_current_config() -> None:
    data = {
        "version": "0.11.8",
        "agent": {"memory": {"trigger": {"max_summary_seconds": 180.0, "max_tool_rounds": 20}}},
    }

    assert clean_retired_config_v118(data) is True
    trigger = data["agent"]["memory"]["trigger"]
    assert "max_summary_seconds" not in trigger
    assert trigger["max_tool_rounds"] == 20
