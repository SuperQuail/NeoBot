from __future__ import annotations

import logging as stdlib_logging
import time

import loguru

from neobot_app.observability.log_records import (
    MAX_FIELD_TEXT_CHARS,
    MAX_MESSAGE_CHARS,
    normalize_record,
    redact_sensitive,
    safe_fields,
)
from neobot_app.observability.logging import configure_loguru, set_verbose_logging


def _giant_sql(chars: int = 300_000) -> str:
    return "INSERT INTO agno_runs (run_id, run_data) VALUES ('x', '" + "a" * chars + "')"


def test_normalize_record_bounds_giant_message_and_returns_fast() -> None:
    """MB 级 SQL 回显曾让脱敏正则灾难性回溯、卡住事件循环数十秒。"""
    record = {
        "name": "aiosqlite",
        "message": _giant_sql(),
        "extra": {"module_name": "aiosqlite"},
        "exception": None,
        "time": 0,
    }
    started = time.perf_counter()
    normalize_record(record)
    elapsed = time.perf_counter() - started

    message = record["message"]
    assert len(message) <= MAX_MESSAGE_CHARS + 40
    assert "<truncated" in message
    assert elapsed < 5.0
    # 截断后仍保留开头，排障能看出是哪条语句。
    assert message.startswith("INSERT INTO agno_runs")


def test_giant_message_redaction_keeps_secret_at_prefix() -> None:
    # 运行时拼接：源码里写死形似密钥的字面量会被密钥扫描器打码，断言就成了空转。
    secret = "-".join(("sk", "abcdefgh", "12345678"))
    record = {
        "name": "app.test",
        "message": f"api_key={secret} " + "x" * 100_000,
        "extra": {"module_name": "app.test"},
        "exception": None,
        "time": 0,
    }
    normalize_record(record)

    message = record["message"]
    assert message.startswith("***REDACTED***")
    assert secret not in message
    assert len(message) <= MAX_MESSAGE_CHARS + 40


def test_redaction_of_long_url_like_text_is_fast() -> None:
    """无界 scheme 字符类在长串上是灾难性回溯（旧实现 20 万字符 >60s）。"""
    text = "x https://" + "a" * 200_000
    started = time.perf_counter()
    redact_sensitive(text)
    elapsed = time.perf_counter() - started

    assert elapsed < 5.0


def test_url_userinfo_redaction_still_works() -> None:
    redacted = redact_sensitive("url=https://admin:hunter2@example.com/x")

    assert "hunter2" not in redacted
    assert "https://" in redacted


def test_safe_fields_bounds_giant_value_and_redacts_first() -> None:
    value = safe_fields("password=hunter2 " + "x" * 100_000)

    assert isinstance(value, str)
    assert "hunter2" not in value
    assert len(value) <= MAX_FIELD_TEXT_CHARS + 40
    assert "<truncated" in value


def test_module_name_and_dict_keys_are_bounded() -> None:
    giant_key = "k" * 100_000
    record = {
        "name": "app.test",
        "message": "ok",
        "extra": {"module_name": "m" * 100_000, giant_key: "v"},
        "exception": None,
        "time": 0,
    }
    started = time.perf_counter()
    normalize_record(record)
    elapsed = time.perf_counter() - started

    assert elapsed < 5.0
    assert len(record["extra"]["module_name"]) <= 240
    assert all(len(key) <= 240 for key in record["extra"]["_neobot_fields"])


def test_aiosqlite_giant_sql_line_is_bounded_even_with_verbose_logging(tmp_path) -> None:
    """即使详细日志打开（aiosqlite DEBUG 落盘），单行也不能再被放大到 MB 级。"""
    log_dir = tmp_path / "logs"
    configure_loguru(log_dir)
    try:
        set_verbose_logging(True)
        stdlib_logging.getLogger("aiosqlite").debug("executing " + _giant_sql(200_000))
    finally:
        set_verbose_logging(False)
        loguru.logger.remove()

    content = (log_dir / "neobot.log").read_text(encoding="utf-8")
    assert "INSERT INTO agno_runs" in content
    assert "<truncated" in content
    assert len(content) < 20_000
