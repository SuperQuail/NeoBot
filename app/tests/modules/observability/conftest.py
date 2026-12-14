"""observability 模块测试公共 fixture。"""

from __future__ import annotations

import logging

import loguru
import pytest


@pytest.fixture(autouse=True)
def isolated_logging():
    """每个用例前后还原 stdlib/loguru 的全局日志状态，避免用例互相污染。"""
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    yield
    loguru.logger.remove()
    loguru.logger.configure(patcher=None, extra={})
    root.handlers, root.level = handlers, level
